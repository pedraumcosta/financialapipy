"""
Bank feeds and reconciliation: import, corrections, feeds without ids, the
matcher's suggestions, what a person does with them, and the background task.
"""

import datetime

import pytest
from django.core.management import call_command
from django.db import IntegrityError, OperationalError, transaction
from django.urls import reverse
from django.utils import timezone

from accounts import bank, ledger, periods, tasks
from accounts.errors import (
    BankLineNotFound,
    MatchAlreadyDecided,
    MatchConflict,
    MatchDoesNotBalance,
    MatchNotFound,
)
from accounts.ledger import credit, debit
from accounts.models import Account, BankMatch, BankMatchItem, BankTransaction, FailedTask, JournalEntry
from accounts.tests.conftest import client_for, make_user
from accounts.usecases import AccountNotFound, NotABankAccount, PeriodClosed, open_account, transfer
from financial_services.celery import app

pytestmark = pytest.mark.django_db

TODAY = timezone.localdate()


def line(external_id, amount_minor, posted_on=TODAY, description='Card payment'):
    return {
        'external_id': external_id,
        'posted_on': posted_on,
        'amount_minor': amount_minor,
        'description': description,
    }


FEED = [line('bank-1', -10000), line('bank-2', 2500), line('bank-3', -99)]


@pytest.fixture
def sent_tasks(monkeypatch):
    """Record the tasks that are sent, without running them."""
    sent = []
    monkeypatch.setattr(tasks.match_bank_transactions, 'delay', sent.append)
    return sent


@pytest.fixture
def failures_stay_in_the_task():
    """Let a task fail as it would on a worker, instead of raising into the test."""
    app.conf.task_eager_propagates = False
    yield
    app.conf.task_eager_propagates = True


@pytest.fixture
def reconciler(db):
    return make_user('reconciler', 'reconcile')


def stored(external_id):
    return BankTransaction.objects.get(external_id=external_id)


def bank_line(account, amount_minor, external_id='x', posted_on=TODAY):
    return BankTransaction.objects.create(
        bank_account=account, external_id=external_id, posted_on=posted_on, amount_minor=amount_minor
    )


def matches(status=None):
    """Each match as (status, rule, bank line ids, entry ids)."""
    found = BankMatch.objects.prefetch_related('items').order_by('pk')
    if status:
        found = found.filter(status=status)
    return [
        (
            match.status,
            match.rule,
            sorted(item.bank_transaction_id for item in match.items.all() if item.bank_transaction_id),
            sorted(item.entry_id for item in match.items.all() if item.entry_id),
        )
        for match in found
    ]


# Import


def test_import_stores_the_lines(casper, sent_tasks):
    result = bank.import_bank_transactions(casper.pk, FEED)

    assert sorted(result['imported']) == ['bank-1', 'bank-2', 'bank-3']
    lines = BankTransaction.objects.order_by('external_id')
    assert list(lines.values_list('bank_account_id', 'external_id', 'amount_minor', 'generated_id')) == [
        (casper.pk, 'bank-1', -10000, False),
        (casper.pk, 'bank-2', 2500, False),
        (casper.pk, 'bank-3', -99, False),
    ]


def test_importing_the_same_bank_file_twice_adds_no_rows(casper, sent_tasks):
    bank.import_bank_transactions(casper.pk, FEED)

    assert bank.import_bank_transactions(casper.pk, FEED) == {'imported': [], 'corrected': []}
    assert BankTransaction.objects.count() == 3


def test_an_overlapping_file_adds_only_the_new_lines(casper, sent_tasks):
    bank.import_bank_transactions(casper.pk, FEED)

    result = bank.import_bank_transactions(casper.pk, FEED[1:] + [line('bank-4', 700)])

    assert result == {'imported': ['bank-4'], 'corrected': []}


def test_the_banks_id_is_unique_per_bank_account_only(casper, basil, sent_tasks):
    bank.import_bank_transactions(casper.pk, FEED)

    assert len(bank.import_bank_transactions(basil.pk, FEED)['imported']) == 3
    with pytest.raises(IntegrityError, match='bank_transaction_unique_per_account'):
        with transaction.atomic():
            bank_line(casper, 1, external_id='bank-1')


def test_import_refuses_an_unknown_account_and_one_that_is_not_an_asset(casper):
    loan = Account.objects.create(name='Loan', type='liability')

    with pytest.raises(AccountNotFound):
        bank.import_bank_transactions(2**40, FEED)
    with pytest.raises(NotABankAccount):
        bank.import_bank_transactions(loan.pk, FEED)


# A feed without ids


def test_lines_without_an_id_get_one_from_their_content(casper, sent_tasks):
    coffee = {'posted_on': TODAY, 'amount_minor': -450, 'description': 'Coffee'}
    feed = [coffee, dict(coffee), {'posted_on': TODAY, 'amount_minor': -1200, 'description': 'Lunch'}]

    first = bank.import_bank_transactions(casper.pk, feed)
    again = bank.import_bank_transactions(casper.pk, feed)

    # Two identical coffees are two lines, and the same file again adds nothing.
    assert len(first['imported']) == 3
    assert again == {'imported': [], 'corrected': []}
    lines = BankTransaction.objects.filter(description='Coffee')
    assert lines.count() == 2
    assert all(external_id.startswith('gen:') for external_id in lines.values_list('external_id', flat=True))
    assert set(lines.values_list('generated_id', flat=True)) == {True}

    # A third coffee on a later resend of the whole day is one new line.
    assert len(bank.import_bank_transactions(casper.pk, feed + [dict(coffee)])['imported']) == 1


# Corrections


def test_a_corrected_line_keeps_its_history(casper, sent_tasks):
    bank.import_bank_transactions(casper.pk, FEED)
    yesterday = TODAY - datetime.timedelta(1)

    result = bank.import_bank_transactions(casper.pk, [line('bank-1', -10500, yesterday, 'Card payment (adjusted)')])

    corrected = stored('bank-1')
    assert result == {'imported': [], 'corrected': ['bank-1']}
    assert (corrected.amount_minor, corrected.posted_on, corrected.description) == (
        -10500,
        yesterday,
        'Card payment (adjusted)',
    )
    assert corrected.corrected_at is not None
    assert list(corrected.revisions.values_list('amount_minor', 'posted_on', 'description')) == [
        (-10000, TODAY, 'Card payment'),
    ]
    # Sending the correction again is not a second correction.
    assert bank.import_bank_transactions(casper.pk, [line('bank-1', -10500, yesterday, 'Card payment (adjusted)')]) == {
        'imported': [],
        'corrected': [],
    }
    assert corrected.revisions.count() == 1


def test_a_correction_to_the_amount_of_a_matched_line_undoes_the_match(casper, basil, reconciler, sent_tasks):
    entry = transfer(casper.pk, basil.pk, 10000).entry
    bank.import_bank_transactions(casper.pk, FEED)
    bank.suggest_matches(casper.pk)
    match = BankMatch.objects.get()
    bank.confirm_match(match.pk, reconciler)

    bank.import_bank_transactions(casper.pk, [line('bank-1', -10500)])

    match.refresh_from_db()
    assert (match.status, match.decided_by) == ('rejected', None)
    assert 'bank corrected line bank-1' in match.note
    # The journal is untouched; the line and the entry are free again.
    assert JournalEntry.objects.filter(pk=entry.pk).exists()
    assert stored('bank-1') in bank.unmatched_lines(casper.pk)
    assert not BankMatchItem.objects.filter(active=True).exists()


def test_a_correction_that_leaves_the_amount_alone_keeps_the_match(casper, basil, sent_tasks):
    transfer(casper.pk, basil.pk, 10000)
    bank.import_bank_transactions(casper.pk, FEED)
    bank.suggest_matches(casper.pk)

    bank.import_bank_transactions(casper.pk, [line('bank-1', -10000, description='Renamed by the bank')])

    assert BankMatch.objects.get().status == 'suggested'
    assert stored('bank-1').revisions.count() == 1


# The task is sent on commit


def test_task_is_sent_once_the_import_commits(casper, sent_tasks, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        bank.import_bank_transactions(casper.pk, FEED)
        # Inside the transaction nothing has been sent.
        assert sent_tasks == []

    assert sent_tasks == [casper.pk]


def test_task_is_not_enqueued_when_the_transaction_rolls_back(casper, sent_tasks, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(RuntimeError):
            with transaction.atomic():
                bank.import_bank_transactions(casper.pk, FEED)
                raise RuntimeError('the request failed after the import')

    assert sent_tasks == []
    assert not BankTransaction.objects.exists()


def test_no_task_is_sent_when_nothing_changed(casper, sent_tasks, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        bank.import_bank_transactions(casper.pk, FEED)
    with django_capture_on_commit_callbacks(execute=True):
        bank.import_bank_transactions(casper.pk, FEED)
    with django_capture_on_commit_callbacks(execute=True):
        bank.import_bank_transactions(casper.pk, [line('bank-1', -1)])  # a correction

    assert sent_tasks == [casper.pk, casper.pk]


# The matcher suggests


def test_the_task_suggests_matches_and_confirms_nothing(casper, basil, django_capture_on_commit_callbacks):
    out = transfer(casper.pk, basil.pk, 10000).entry  # money out of Casper
    back = transfer(basil.pk, casper.pk, 2500).entry  # money in

    # The task runs in process here, after the commit, as a worker would.
    with django_capture_on_commit_callbacks(execute=True):
        bank.import_bank_transactions(casper.pk, FEED)

    assert matches() == [
        ('suggested', 'exact', [stored('bank-1').pk], [out.pk]),
        ('suggested', 'exact', [stored('bank-2').pk], [back.pk]),
    ]
    assert list(bank.unmatched_lines(casper.pk)) == [stored('bank-3')]
    # Running it again, as a redelivered task would, suggests nothing twice.
    assert bank.suggest_matches(casper.pk) == 0


def test_matching_looks_at_direction_and_at_the_date_window(casper, basil):
    fees = Account.objects.create(name='Fees', type='expense')
    lines = [debit(fees.pk, 300), credit(casper.pk, 300)]
    ledger.post_entry(lines, memo='Fee', entry_date=TODAY - datetime.timedelta(days=4))
    near = ledger.post_entry(lines, memo='Fee', entry_date=TODAY - datetime.timedelta(days=3))
    transfer(basil.pk, casper.pk, 300)  # the same amount, coming in
    fee = bank_line(casper, -300)

    assert bank.suggest_matches(casper.pk) == 1

    assert matches() == [('suggested', 'exact', [fee.pk], [near.pk])]


def test_one_bank_line_for_several_entries(casper, basil):
    # Three customer payments, deposited together: the bank shows one line.
    payments = [transfer(basil.pk, casper.pk, amount).entry for amount in (1200, 800, 500)]
    transfer(basil.pk, casper.pk, 7)  # unrelated
    deposit = bank_line(casper, 2500)

    assert bank.suggest_matches(casper.pk) == 1

    assert matches() == [('suggested', 'sum', [deposit.pk], sorted(entry.pk for entry in payments))]


def test_an_entry_between_two_bank_accounts_is_matched_once_on_each(casper, basil):
    entry = transfer(casper.pk, basil.pk, 4000).entry
    out, into = bank_line(casper, -4000, 'out'), bank_line(basil, 4000, 'in')

    assert (bank.suggest_matches(casper.pk), bank.suggest_matches(basil.pk)) == (1, 1)

    assert matches() == [
        ('suggested', 'exact', [out.pk], [entry.pk]),
        ('suggested', 'exact', [into.pk], [entry.pk]),
    ]


def test_an_entry_is_suggested_for_one_bank_line_only(casper, basil):
    entry = transfer(casper.pk, basil.pk, 500).entry
    first, second = bank_line(casper, -500, 'first'), bank_line(casper, -500, 'second')

    assert bank.suggest_matches(casper.pk) == 1

    assert matches() == [('suggested', 'exact', [first.pk], [entry.pk])]
    assert list(bank.unmatched_lines(casper.pk)) == [second]


# A person decides


def test_confirm_and_reject(casper, basil, reconciler):
    entry = transfer(casper.pk, basil.pk, 500).entry
    first, second = bank_line(casper, -500, 'first'), bank_line(casper, -500, 'second')
    bank.suggest_matches(casper.pk)
    suggestion = BankMatch.objects.get()

    rejected = bank.reject_match(suggestion.pk, reconciler, note='That was the other payment')

    assert (rejected.status, rejected.decided_by, rejected.note) == (
        'rejected',
        reconciler,
        'That was the other payment',
    )
    # The same pair is not suggested again; the entry goes to the next line.
    assert bank.suggest_matches(casper.pk) == 1
    assert matches('suggested') == [('suggested', 'exact', [second.pk], [entry.pk])]

    confirmed = bank.confirm_match(BankMatch.objects.get(status='suggested').pk, reconciler)
    assert (confirmed.status, confirmed.decided_by) == ('confirmed', reconciler)
    for decide in (bank.confirm_match, bank.reject_match):
        with pytest.raises(MatchAlreadyDecided):
            decide(rejected.pk, reconciler)
    with pytest.raises(MatchAlreadyDecided):
        bank.confirm_match(confirmed.pk, reconciler)
    with pytest.raises(MatchNotFound):
        bank.confirm_match(2**40, reconciler)
    assert list(bank.unmatched_lines(casper.pk)) == [first]

    # A confirmed match can be undone.
    assert bank.reject_match(confirmed.pk, reconciler).status == 'rejected'
    assert bank.unmatched_lines(casper.pk).count() == 2


def test_a_manual_match_of_several_lines_and_entries(casper, basil, reconciler):
    entries = [transfer(basil.pk, casper.pk, amount).entry for amount in (7000, 3000)]
    lines = [bank_line(casper, amount, f'part-{amount}') for amount in (6000, 2500, 1500)]

    match = bank.manual_match(casper.pk, [line.pk for line in lines], [entry.pk for entry in entries], reconciler)

    assert (match.status, match.rule, match.created_by, match.decided_by) == (
        'confirmed',
        'manual',
        reconciler,
        reconciler,
    )
    assert bank.unmatched_lines(casper.pk).count() == 0


def test_a_manual_match_must_add_up_and_use_free_members(casper, basil, reconciler):
    entry = transfer(basil.pk, casper.pk, 7000).entry
    right, wrong = bank_line(casper, 7000, 'right'), bank_line(casper, 6999, 'wrong')
    other_account_line = bank_line(basil, 7000, 'other')

    with pytest.raises(MatchDoesNotBalance, match='7000'):
        bank.manual_match(casper.pk, [wrong.pk], [entry.pk], reconciler)
    with pytest.raises(BankLineNotFound):
        bank.manual_match(casper.pk, [other_account_line.pk], [entry.pk], reconciler)
    with pytest.raises(MatchDoesNotBalance):
        bank.manual_match(casper.pk, [right.pk], [2**40], reconciler)

    bank.manual_match(casper.pk, [right.pk], [entry.pk], reconciler)
    with pytest.raises(MatchConflict):
        bank.manual_match(casper.pk, [right.pk], [entry.pk], reconciler)
    # The service's check aside, the database holds it.
    with pytest.raises(IntegrityError, match='bank_line_in_one_active_match'):
        with transaction.atomic():
            BankMatchItem.objects.create(match=BankMatch.objects.get(), bank_account=casper, bank_transaction=right)


# Posting from a bank line


def test_post_an_entry_from_an_unmatched_bank_line(casper, reconciler):
    fees = open_account('Bank fees', type='expense')
    interest = open_account('Interest', type='revenue')
    charge = bank_line(casper, -1500, 'charge', TODAY - datetime.timedelta(2))
    received = bank_line(casper, 40, 'interest')
    BankTransaction.objects.filter(pk=charge.pk).update(description='Monthly fee')

    entry, match = bank.post_from_bank_line(casper.pk, charge.pk, fees.pk, reconciler)
    bank.post_from_bank_line(casper.pk, received.pk, interest.pk, reconciler, memo='December interest')

    assert (entry.memo, entry.entry_date, entry.posted_by) == ('Monthly fee', charge.posted_on, reconciler)
    assert set(entry.lines.values_list('account_id', 'debit_minor', 'credit_minor')) == {
        (fees.pk, 1500, 0),
        (casper.pk, 0, 1500),
    }
    assert (match.status, match.rule) == ('confirmed', 'posted')
    assert Account.objects.get(pk=casper.pk).balance_minor == 100000 - 1500 + 40
    assert Account.objects.get(pk=interest.pk).balance_minor == 40
    assert bank.unmatched_lines(casper.pk).count() == 0
    assert ledger.accounts_out_of_balance() == []

    with pytest.raises(MatchConflict):
        bank.post_from_bank_line(casper.pk, charge.pk, fees.pk, reconciler)
    with pytest.raises(BankLineNotFound):
        bank.post_from_bank_line(casper.pk, 2**40, fees.pk, reconciler)


def test_a_bank_line_dated_in_a_closed_period_is_posted_in_an_open_one(casper, reconciler):
    fees = open_account('Bank fees', type='expense')
    late = bank_line(casper, -1500, 'late', datetime.date(2026, 11, 28))
    november = periods.create_period('November', datetime.date(2026, 11, 1), datetime.date(2026, 11, 30))
    periods.close_period(november.pk)

    with pytest.raises(PeriodClosed):
        bank.post_from_bank_line(casper.pk, late.pk, fees.pk, reconciler)
    # Nothing was left behind by the refusal.
    assert not BankMatch.objects.exists()

    entry, _ = bank.post_from_bank_line(casper.pk, late.pk, fees.pk, reconciler, entry_date=datetime.date(2026, 12, 1))
    assert entry.entry_date == datetime.date(2026, 12, 1)


# The task: retries, and the list of what failed for good


def test_a_database_error_is_retried_and_recorded_when_the_retries_run_out(
    casper, monkeypatch, capsys, failures_stay_in_the_task
):
    attempts = []

    def fail(account_id):
        attempts.append(account_id)
        raise OperationalError('the database went away')

    monkeypatch.setattr(bank, 'suggest_matches', fail)
    task = tasks.match_bank_transactions
    assert (task.max_retries, task.retry_backoff, task.autoretry_for) == (5, True, (OperationalError,))

    result = task.apply(args=[casper.pk], throw=False)

    # The first attempt and five retries, then it is written down.
    assert result.failed()
    assert len(attempts) == 6
    failed = FailedTask.objects.get()
    assert (failed.name, failed.args, failed.retried_at) == (
        'accounts.tasks.match_bank_transactions',
        [casper.pk],
        None,
    )
    assert 'the database went away' in failed.error

    monkeypatch.undo()
    bank_line(casper, -5)
    call_command('retry_failed_tasks')
    assert 'Sent 1 failed tasks again.' in capsys.readouterr().out
    assert FailedTask.objects.get().retried_at is not None
    call_command('retry_failed_tasks')
    assert 'Sent 0 failed tasks again.' in capsys.readouterr().out


def test_a_task_that_fails_for_another_reason_is_recorded_without_retries(
    casper, monkeypatch, failures_stay_in_the_task
):
    attempts = []

    def fail(account_id):
        attempts.append(account_id)
        raise ValueError('a bug')

    monkeypatch.setattr(bank, 'suggest_matches', fail)

    assert tasks.match_bank_transactions.apply(args=[casper.pk], throw=False).failed()
    assert len(attempts) == 1
    assert "ValueError('a bug')" in FailedTask.objects.get().error


# The endpoints


def import_url(account):
    return reverse('account-bank-transactions', kwargs={'pk': account.pk})


def iso(feed):
    return {'transactions': [{**item, 'posted_on': item['posted_on'].isoformat()} for item in feed]}


def test_import_endpoint_reports_new_corrected_and_duplicate_lines(api_client, casper):
    first = api_client.post(import_url(casper), iso(FEED))
    second = api_client.post(import_url(casper), iso(FEED))
    third = api_client.post(import_url(casper), iso([line('bank-1', -1), line('bank-2', 2500), line('bank-9', 9)]))

    assert first.data == {'received': 3, 'imported': 3, 'corrected': 0, 'duplicates': 0}
    assert second.data == {'received': 3, 'imported': 0, 'corrected': 0, 'duplicates': 3}
    assert third.data == {'received': 3, 'imported': 1, 'corrected': 1, 'duplicates': 1}


def test_import_endpoint_accepts_lines_without_ids(api_client, casper):
    payload = {'transactions': [{'posted_on': '2026-12-09', 'amount_minor': -450, 'description': 'Coffee'}] * 2}

    assert api_client.post(import_url(casper), payload).data['imported'] == 2
    assert api_client.post(import_url(casper), payload).data['duplicates'] == 2


@pytest.mark.parametrize(
    'payload',
    [
        {},
        {'transactions': []},
        {'transactions': [{'external_id': 'a', 'posted_on': '2026-12-09'}]},
        {'transactions': [{'external_id': 'a', 'posted_on': '2026-12-09', 'amount_minor': 0}]},
        {'transactions': [{'external_id': 'a', 'posted_on': 'today', 'amount_minor': 5}]},
    ],
)
def test_import_endpoint_refuses_a_malformed_body(api_client, casper, payload):
    assert api_client.post(import_url(casper), payload).status_code == 400
    assert not BankTransaction.objects.exists()


def test_import_endpoint_refusals(api_client, casper):
    loan = open_account('Loan', type='liability')
    payload = {'transactions': [{'external_id': 'a', 'posted_on': '2026-12-09', 'amount_minor': 5}]}

    response = api_client.post(import_url(loan), payload)
    assert (response.status_code, response.data['code']) == (422, 'not_a_bank_account')
    response = api_client.post(reverse('account-bank-transactions', kwargs={'pk': 2**40}), payload)
    assert (response.status_code, response.data['code']) == (404, 'account_not_found')


def test_reconciliation_over_the_api(casper, basil, reconciler):
    client = client_for(reconciler)
    poster = client_for(make_user('poster', 'post_entries'))
    fees = open_account('Bank fees', type='expense')
    entry = transfer(casper.pk, basil.pk, 10000).entry
    paid, charge = bank_line(casper, -10000, 'paid'), bank_line(casper, -99, 'charge')
    lines_url = import_url(casper)

    def states():
        return {row['external_id']: (row['state'], row['match']) for row in client.get(lines_url).data['results']}

    assert states() == {'paid': ('unmatched', None), 'charge': ('unmatched', None)}
    assert client.post(reverse('account-detail', kwargs={'pk': casper.pk}) + '/suggest-matches').data == {
        'suggested': 1
    }

    suggestion = client.get(reverse('bank-match-list'), {'account': casper.pk, 'status': 'suggested'}).data['results'][
        0
    ]
    assert (suggestion['rule'], suggestion['bank_transactions'], suggestion['entries']) == (
        'exact',
        [paid.pk],
        [entry.pk],
    )
    assert states()['paid'] == ('suggested', suggestion['id'])
    assert [row['external_id'] for row in client.get(lines_url, {'state': 'unmatched'}).data['results']] == ['charge']

    match_url = reverse('bank-match-detail', kwargs={'pk': suggestion['id']})
    confirmed = client.post(match_url + '/confirm')
    assert (confirmed.data['status'], confirmed.data['decided_by']) == ('confirmed', reconciler.pk)
    assert client.post(match_url + '/confirm').data['code'] == 'match_already_decided'
    assert client.get(match_url).data['status'] == 'confirmed'

    # The charge has no entry: post one from the line. That needs the right to post.
    post_url = f'{lines_url}/{charge.pk}/post'
    assert client.post(post_url, {'account': fees.pk}).status_code == 403
    posted = poster.post(post_url, {'account': fees.pk}, headers={'Idempotency-Key': 'fee-1'})
    replay = poster.post(post_url, {'account': fees.pk}, headers={'Idempotency-Key': 'fee-1'})
    assert (posted.status_code, replay.json()) == (201, posted.json())
    assert posted.data['match']['rule'] == 'posted'
    assert len(posted.data['entry']['lines']) == 2
    assert {state for state, _ in states().values()} == {'confirmed'}
    assert Account.objects.get(pk=fees.pk).balance_minor == 99

    # Undo the first match and redo it by hand.
    assert client.post(match_url + '/reject', {'note': 'Checking'}).data['status'] == 'rejected'
    manual = client.post(
        reverse('bank-match-list'), {'account': casper.pk, 'bank_transactions': [paid.pk], 'entries': [entry.pk]}
    )
    assert (manual.status_code, manual.data['rule'], manual.data['status']) == (201, 'manual', 'confirmed')
    unbalanced = client.post(
        reverse('bank-match-list'), {'account': basil.pk, 'bank_transactions': [paid.pk], 'entries': [entry.pk]}
    )
    assert unbalanced.data['code'] == 'bank_line_not_found'
    assert client.get(reverse('bank-match-detail', kwargs={'pk': 2**40})).data['code'] == 'match_not_found'


def test_reconciling_is_its_own_permission(api_client, casper, basil):
    transfer(casper.pk, basil.pk, 500)
    bank_line(casper, -500)
    bank.suggest_matches(casper.pk)
    url = reverse('bank-match-detail', kwargs={'pk': BankMatch.objects.get().pk})

    # The bookkeeper may post and reverse, and may look.
    assert api_client.get(url).status_code == 200
    assert api_client.post(url + '/confirm').status_code == 403
    assert api_client.post(reverse('bank-match-list'), {}).status_code == 403
