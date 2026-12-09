"""
Drafts, approvals, who may undo what, and who may post where.
"""

import datetime
import threading

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.urls import reverse
from django.utils import timezone

from accounts import access, approvals, ledger, periods
from accounts.errors import (
    AccountForbidden,
    DraftAlreadyDecided,
    DraftNotFound,
    NotThePreparer,
    SelfApproval,
    SelfReversal,
)
from accounts.ledger import credit, debit
from accounts.models import Account, DraftEntry, JournalEntry
from accounts.tests.conftest import client_for, make_user
from accounts.usecases import (
    AccountClosed,
    AccountNotFound,
    InsufficientFunds,
    PeriodClosed,
    UnbalancedEntry,
    close_account,
    transfer,
)

pytestmark = pytest.mark.django_db

TIMEOUT = 10


@pytest.fixture
def preparer(db):
    return make_user('preparer', 'prepare_entries')


@pytest.fixture
def approver(db):
    return make_user('approver', 'approve_entries')


def balances(*accounts):
    return [Account.objects.get(pk=account.pk).balance_minor for account in accounts]


def draft_of(casper, basil, preparer, amount_minor=10000, **keywords):
    return approvals.prepare_draft(
        [debit(basil.pk, amount_minor), credit(casper.pk, amount_minor)],
        memo='Supplier payment',
        prepared_by=preparer,
        **keywords,
    )


# A draft


def test_a_draft_posts_nothing(casper, basil, preparer):
    entries = JournalEntry.objects.count()

    draft = draft_of(casper, basil, preparer)

    assert (draft.status, draft.prepared_by, draft.entry) == ('pending', preparer, None)
    assert draft.entry_date == timezone.localdate()
    assert JournalEntry.objects.count() == entries
    assert balances(casper, basil) == [100000, 65025]
    assert ledger.trial_balance()['totals'][0]['debit_minor'] == 165025


def test_a_draft_is_checked_for_what_can_be_known_before_posting(casper, basil, preparer):
    with pytest.raises(UnbalancedEntry):
        approvals.prepare_draft([debit(basil.pk, 100), credit(casper.pk, 99)], memo='Off', prepared_by=preparer)
    with pytest.raises(AccountNotFound):
        approvals.prepare_draft([debit(2**40, 100), credit(casper.pk, 100)], memo='Nowhere', prepared_by=preparer)
    # More than Casper holds: allowed in a draft, because the balance may
    # change before anyone approves it.
    assert draft_of(casper, basil, preparer, amount_minor=999999).status == 'pending'
    assert not DraftEntry.objects.exclude(memo='Supplier payment').exists()


# Approval is the posting event


def test_approving_a_draft_posts_the_entry(casper, basil, preparer, approver):
    draft = draft_of(casper, basil, preparer)

    approved = approvals.approve_draft(draft.pk, approver, note='Checked against the invoice')

    entry = approved.entry
    assert (approved.status, approved.decided_by, approved.decision_note) == (
        'approved',
        approver,
        'Checked against the invoice',
    )
    assert (entry.posted_by, entry.prepared_by, entry.memo) == (approver, preparer, 'Supplier payment')
    assert set(entry.lines.values_list('account_id', 'debit_minor', 'credit_minor')) == {
        (basil.pk, 10000, 0),
        (casper.pk, 0, 10000),
    }
    assert balances(casper, basil) == [90000, 75025]
    assert ledger.accounts_out_of_balance() == []


def test_the_preparer_cannot_approve_their_own_draft(casper, basil, preparer):
    both = make_user('both', 'prepare_entries', 'approve_entries')
    draft = draft_of(casper, basil, both)

    with pytest.raises(SelfApproval):
        approvals.approve_draft(draft.pk, both)

    assert DraftEntry.objects.get(pk=draft.pk).status == 'pending'
    assert balances(casper, basil) == [100000, 65025]
    # The service's check aside, the database holds the rule.
    with pytest.raises(IntegrityError, match='draft_entry_not_approved_by_its_preparer'):
        with transaction.atomic():
            DraftEntry.objects.filter(pk=draft.pk).update(
                status='approved',
                decided_by=both,
                decided_at=timezone.now(),
                entry=transfer(casper.pk, basil.pk, 1).entry,
            )


def test_a_draft_that_cannot_be_posted_stays_pending(casper, basil, preparer, approver):
    draft = draft_of(casper, basil, preparer, amount_minor=999999)

    with pytest.raises(InsufficientFunds):
        approvals.approve_draft(draft.pk, approver)

    draft.refresh_from_db()
    assert (draft.status, draft.entry, draft.decided_by) == ('pending', None, None)


def test_the_balance_is_checked_at_approval_not_at_drafting(casper, basil, preparer, approver):
    draft = draft_of(casper, basil, preparer, amount_minor=100000)  # all Casper holds
    transfer(casper.pk, basil.pk, 1)  # and then Casper spends a cent

    with pytest.raises(InsufficientFunds):
        approvals.approve_draft(draft.pk, approver)


def test_a_period_that_closed_while_the_draft_waited(casper, basil, preparer, approver):
    november = periods.create_period('November', datetime.date(2026, 11, 1), datetime.date(2026, 11, 30))
    draft = draft_of(casper, basil, preparer, entry_date=datetime.date(2026, 11, 20))
    periods.close_period(november.pk)

    with pytest.raises(PeriodClosed):
        approvals.approve_draft(draft.pk, approver)
    assert DraftEntry.objects.get(pk=draft.pk).status == 'pending'

    # The approver moves it to an open date; the draft keeps the date it was written with.
    approved = approvals.approve_draft(draft.pk, approver, entry_date=datetime.date(2026, 12, 1))
    assert (approved.entry.entry_date, approved.entry_date) == (datetime.date(2026, 12, 1), datetime.date(2026, 11, 20))


def test_an_account_that_closed_while_the_draft_waited(casper, basil, preparer, approver):
    empty = Account.objects.create(name='Empty')
    draft = approvals.prepare_draft([debit(empty.pk, 5), credit(casper.pk, 5)], memo='Late', prepared_by=preparer)
    close_account(empty.pk)

    with pytest.raises(AccountClosed):
        approvals.approve_draft(draft.pk, approver)
    with pytest.raises(AccountClosed):
        approvals.prepare_draft([debit(empty.pk, 5), credit(casper.pk, 5)], memo='Later', prepared_by=preparer)


def test_a_decided_draft_cannot_be_decided_again(casper, basil, preparer, approver):
    approved = draft_of(casper, basil, preparer)
    rejected = draft_of(casper, basil, preparer)
    withdrawn = draft_of(casper, basil, preparer)
    approvals.approve_draft(approved.pk, approver)
    approvals.reject_draft(rejected.pk, approver, note='Wrong supplier')
    approvals.withdraw_draft(withdrawn.pk, preparer)

    for draft in (approved, rejected, withdrawn):
        for decide in (approvals.approve_draft, approvals.reject_draft, approvals.withdraw_draft):
            with pytest.raises(DraftAlreadyDecided):
                decide(draft.pk, approver)
    assert balances(casper, basil) == [90000, 75025]
    assert DraftEntry.objects.get(pk=rejected.pk).decision_note == 'Wrong supplier'
    with pytest.raises(DraftNotFound):
        approvals.approve_draft(2**40, approver)


def test_only_the_preparer_withdraws(casper, basil, preparer, approver):
    draft = draft_of(casper, basil, preparer)

    with pytest.raises(NotThePreparer):
        approvals.withdraw_draft(draft.pk, approver)

    assert approvals.withdraw_draft(draft.pk, preparer).status == 'withdrawn'


@pytest.mark.django_db(transaction=True)
def test_two_approvers_at_the_same_moment_post_one_entry(casper, basil, preparer):
    draft = draft_of(casper, basil, preparer)
    approvers = [make_user(f'approver-{number}', 'approve_entries') for number in range(8)]
    start = threading.Barrier(len(approvers), timeout=TIMEOUT)
    outcomes = []

    def approve(user):
        try:
            start.wait()
            approvals.approve_draft(draft.pk, user)
            outcomes.append('approved')
        except DraftAlreadyDecided:
            outcomes.append('already decided')
        finally:
            connection.close()

    threads = [threading.Thread(target=approve, args=(user,), daemon=True) for user in approvers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(TIMEOUT)

    assert sorted(outcomes) == ['already decided'] * 7 + ['approved']
    assert JournalEntry.objects.filter(memo='Supplier payment').count() == 1
    assert balances(casper, basil) == [90000, 75025]


# Who may undo what


def test_an_entry_is_not_reversed_by_its_poster_or_its_preparer(casper, basil, preparer, approver):
    entry = approvals.approve_draft(draft_of(casper, basil, preparer).pk, approver).entry
    third = make_user('third')

    for user in (preparer, approver):
        with pytest.raises(SelfReversal):
            approvals.refuse_reversal_of_own_entry(entry.pk, user)
    approvals.refuse_reversal_of_own_entry(entry.pk, third)
    # An entry the system posted has neither.
    approvals.refuse_reversal_of_own_entry(transfer(casper.pk, basil.pk, 1).entry_id, third)


# Who may post where


def test_a_restricted_account_takes_lines_only_from_listed_users(casper, basil, preparer, approver):
    poster = make_user('poster', 'post_entries')
    payroll = Account.objects.create(name='Payroll', type='expense')
    lines = [debit(payroll.pk, 500), credit(casper.pk, 500)]
    access.set_access(payroll.pk, restricted=True, user_ids=[approver.pk])

    with pytest.raises(AccountForbidden, match=f'account {payroll.pk}'):
        ledger.post_entry(lines, memo='Payroll', posted_by=poster)
    with pytest.raises(AccountForbidden):
        approvals.prepare_draft(lines, memo='Payroll', prepared_by=preparer)
    assert balances(payroll) == [0]

    # A listed user may; so may the system, and a superuser.
    ledger.post_entry(lines, memo='Payroll', posted_by=approver)
    ledger.post_entry(lines, memo='Payroll')
    ledger.post_entry(lines, memo='Payroll', posted_by=get_user_model().objects.create_superuser('root'))
    assert balances(payroll) == [1500]

    # Unrestricted again: anyone who may post.
    access.set_access(payroll.pk, restricted=False, user_ids=[])
    ledger.post_entry(lines, memo='Payroll', posted_by=poster)


def test_the_approver_needs_access_too(casper, preparer, approver):
    payroll = Account.objects.create(name='Payroll', type='expense')
    access.set_access(payroll.pk, restricted=True, user_ids=[preparer.pk])
    draft = approvals.prepare_draft(
        [debit(payroll.pk, 500), credit(casper.pk, 500)], memo='Payroll', prepared_by=preparer
    )

    with pytest.raises(AccountForbidden):
        approvals.approve_draft(draft.pk, approver)

    access.set_access(payroll.pk, restricted=True, user_ids=[preparer.pk, approver.pk])
    assert approvals.approve_draft(draft.pk, approver).status == 'approved'


def test_a_period_close_sweeps_restricted_accounts(casper):
    closer = make_user('controller', 'close_periods')
    sales = Account.objects.create(name='Sales', type='revenue')
    ledger.post_entry(
        [debit(casper.pk, 900), credit(sales.pk, 900)], memo='Sale', entry_date=datetime.date(2026, 11, 5)
    )
    access.set_access(sales.pk, restricted=True, user_ids=[])
    november = periods.create_period('November', datetime.date(2026, 11, 1), datetime.date(2026, 11, 30))

    closed = periods.close_period(november.pk, closed_by=closer, transfer_income=True)

    assert closed.closing_entry is not None
    assert balances(sales) == [0]
    periods.reopen_period(november.pk, reopened_by=closer)
    assert balances(sales) == [900]


# The endpoints


def entry_payload(casper, basil, amount_minor=10000):
    return {
        'memo': 'Supplier payment',
        'lines': [
            {'account': basil.pk, 'debit_minor': amount_minor},
            {'account': casper.pk, 'credit_minor': amount_minor},
        ],
    }


def test_draft_endpoints_from_preparation_to_posting(casper, basil, preparer, approver):
    prepare, approve = client_for(preparer), client_for(approver)

    created = prepare.post(reverse('draft-list'), entry_payload(casper, basil), headers={'Idempotency-Key': 'd-1'})
    again = prepare.post(reverse('draft-list'), entry_payload(casper, basil), headers={'Idempotency-Key': 'd-1'})
    assert (created.status_code, again.json()) == (201, created.json())
    assert (created.data['status'], created.data['prepared_by'], created.data['entry']) == (
        'pending',
        preparer.pk,
        None,
    )
    assert len(created.data['lines']) == 2
    url = reverse('draft-detail', kwargs={'pk': created.data['id']})

    queue = approve.get(reverse('draft-list'), {'status': 'pending'})
    assert [draft['id'] for draft in queue.data['results']] == [created.data['id']]

    approved = approve.post(url + '/approve', {'note': 'Fine'}, headers={'Idempotency-Key': 'a-1'})
    replay = approve.post(url + '/approve', {'note': 'Fine'}, headers={'Idempotency-Key': 'a-1'})
    assert (approved.status_code, replay.json()) == (200, approved.json())
    assert (approved.data['status'], approved.data['decided_by']) == ('approved', approver.pk)
    entry = approve.get(reverse('entry-detail', kwargs={'pk': approved.data['entry']}))
    assert (entry.data['posted_by'], entry.data['prepared_by']) == (approver.pk, preparer.pk)
    assert balances(casper, basil) == [90000, 75025]

    assert approve.post(url + '/approve').data['code'] == 'draft_already_decided'
    assert approve.get(reverse('draft-list'), {'status': 'pending'}).data['results'] == []
    assert approve.get(reverse('draft-detail', kwargs={'pk': 2**40})).data['code'] == 'draft_not_found'


def test_draft_endpoint_refusals_and_permissions(casper, basil, preparer, approver):
    prepare, approve = client_for(preparer), client_for(approver)
    url = reverse(
        'draft-detail', kwargs={'pk': prepare.post(reverse('draft-list'), entry_payload(casper, basil)).data['id']}
    )

    # Preparing and approving are different permissions, and neither posts directly.
    assert approve.post(reverse('draft-list'), entry_payload(casper, basil)).status_code == 403
    assert prepare.post(url + '/approve').status_code == 403
    assert prepare.post(url + '/reject').status_code == 403
    assert prepare.post(reverse('entry-list'), entry_payload(casper, basil)).status_code == 403
    assert approve.post(reverse('entry-list'), entry_payload(casper, basil)).status_code == 403

    both = client_for(make_user('both', 'prepare_entries', 'approve_entries'))
    own = reverse(
        'draft-detail', kwargs={'pk': both.post(reverse('draft-list'), entry_payload(casper, basil)).data['id']}
    )
    refused = both.post(own + '/approve')
    assert (refused.status_code, refused.data['code']) == (403, 'self_approval')
    assert both.post(url + '/withdraw').data['code'] == 'not_the_preparer'

    assert approve.post(url + '/reject', {'note': 'Duplicate'}).data['status'] == 'rejected'
    assert both.post(own + '/withdraw').data['status'] == 'withdrawn'
    unbalanced = entry_payload(casper, basil)
    unbalanced['lines'][0]['debit_minor'] = 1
    assert prepare.post(reverse('draft-list'), unbalanced).data['code'] == 'unbalanced_entry'
    assert balances(casper, basil) == [100000, 65025]


def test_reversal_endpoint_refuses_the_poster(casper, basil):
    poster_user = make_user('poster', 'post_entries', 'reverse_entries')
    poster = client_for(poster_user)
    other = client_for(make_user('other', 'reverse_entries'))
    entry_id = poster.post(reverse('entry-list'), entry_payload(casper, basil)).data['id']
    url = reverse('entry-reversal', kwargs={'pk': entry_id})

    refused = poster.post(url)

    assert (refused.status_code, refused.data['code']) == (403, 'self_reversal')
    assert other.post(url).status_code == 201


def test_account_access_endpoint(casper, basil):
    manager = client_for(make_user('manager', 'manage_account_access'))
    poster_user = make_user('poster', 'post_entries')
    poster = client_for(poster_user)
    url = reverse('account-detail', kwargs={'pk': basil.pk}) + '/access'

    assert manager.get(url).data == {'restricted': False, 'users': []}
    assert poster.put(url, {'restricted': True, 'users': []}).status_code == 403

    assert manager.put(url, {'restricted': True, 'users': []}).data == {'restricted': True, 'users': []}
    assert poster.get(reverse('account-detail', kwargs={'pk': basil.pk})).data['restricted'] is True
    refused = poster.post(
        reverse('transfer-list'), {'from_account': casper.pk, 'to_account': basil.pk, 'amount_minor': 5}
    )
    assert (refused.status_code, refused.data['code']) == (403, 'account_forbidden')

    # Unknown user ids are ignored; the list is replaced, not added to.
    granted = manager.put(url, {'restricted': True, 'users': [poster_user.pk, 2**40]})
    assert granted.data == {'restricted': True, 'users': [poster_user.pk]}
    assert (
        poster.post(
            reverse('transfer-list'), {'from_account': casper.pk, 'to_account': basil.pk, 'amount_minor': 5}
        ).status_code
        == 201
    )
    assert manager.get(reverse('account-detail', kwargs={'pk': 2**40}) + '/access').data['code'] == 'account_not_found'
