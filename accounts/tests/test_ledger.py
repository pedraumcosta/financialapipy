"""
The ledger's rules, each checked twice where the database also holds it:
once through the service, and once by writing rows with the ORM as code
that bypasses the service would.

The balance rule is a deferred constraint trigger: it runs at commit. A test
that pytest-django wraps in a transaction never commits, so the tests of the
database rules are marked transaction=True.
"""

import threading
from decimal import Decimal

import pytest
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from hypothesis import given, settings
from hypothesis import strategies as st

from accounts import ledger, rates
from accounts.ledger import credit, debit
from accounts.models import Account, JournalEntry, JournalLine, Transfer, default_entity
from accounts.usecases import (
    AccountNotFound,
    EntryAlreadyReversed,
    EntryNotFound,
    InsufficientFunds,
    InvalidEntry,
    RateNotFound,
    UnbalancedEntry,
    open_account,
    transfer,
)

pytestmark = pytest.mark.django_db


def balances(*accounts):
    return [Account.objects.get(pk=account.pk).balance_minor for account in accounts]


def lines_of(entry):
    return list(entry.lines.order_by('pk').values_list('account_id', 'debit_minor', 'credit_minor'))


def insert_entry(*lines):
    """Write an entry with the ORM, without the service."""
    entry = JournalEntry.objects.create(entry_date=timezone.localdate(), memo='Written directly')
    JournalLine.objects.bulk_create(
        JournalLine(
            entry=entry, account=account, debit_minor=debit_minor, credit_minor=credit_minor, currency=account.currency
        )
        for account, debit_minor, credit_minor in lines
    )
    return entry


# Posting


def test_transfer_posts_one_entry_with_two_lines(casper, basil):
    opening_entries = JournalEntry.objects.count()

    record = transfer(casper.pk, basil.pk, 10000)

    assert JournalEntry.objects.count() == opening_entries + 1
    assert lines_of(record.entry) == [(basil.pk, 10000, 0), (casper.pk, 0, 10000)]
    assert record.entry.entry_date == timezone.localdate()
    assert record.entry.memo == f'Transfer from account {casper.pk} to account {basil.pk}'
    assert set(record.entry.lines.values_list('currency', flat=True)) == {'USD'}


def test_post_entry_with_more_than_two_lines(casper, basil):
    fees = Account.objects.create(name='Bank fees', type='expense')

    entry = ledger.post_entry(
        [debit(basil.pk, 9900), debit(fees.pk, 100), credit(casper.pk, 10000)],
        memo='Transfer with a fee',
    )

    assert balances(casper, basil, fees) == [90000, 74925, 100]
    assert len(lines_of(entry)) == 3


def test_a_credit_raises_the_balance_of_a_liability(casper):
    loan = Account.objects.create(name='Loan', type='liability')

    ledger.post_entry([debit(casper.pk, 5000), credit(loan.pk, 5000)], memo='Loan received')

    assert balances(casper, loan) == [105000, 5000]
    assert ledger.accounts_out_of_balance() == []


def test_only_an_equity_account_may_go_below_zero(casper):
    loan = open_account('Loan', type='liability', balance_minor=150000)
    equity = Account.objects.get(code='OPENING-USD')

    # 100,000 of assets less a 150,000 liability: a deficit of 50,000.
    assert balances(casper, loan) == [100000, 150000]
    assert ledger.balance_of(equity) == -50000
    assert ledger.accounts_out_of_balance() == []
    with pytest.raises(InsufficientFunds):
        ledger.post_entry([debit(loan.pk, 150001), credit(equity.pk, 150001)], memo='Too much')


@pytest.mark.parametrize(
    'lines',
    [
        [],
        [(1, 100, 0)],
        [(1, 100, 0), (2, 100, 100)],
        [(1, 100, 0), (2, 0, 0)],
        [(1, 100, 0), (2, 0, -100)],
        [(1, 100.0, 0), (2, 0, 100)],
        [(1, True, 0), (2, 0, 1)],
    ],
)
def test_post_entry_refuses_malformed_lines(lines):
    with pytest.raises(InvalidEntry):
        ledger.post_entry(lines, memo='Malformed')

    assert not JournalEntry.objects.exists()


def test_post_entry_refuses_an_unknown_account(casper):
    with pytest.raises(AccountNotFound):
        ledger.post_entry([debit(casper.pk, 100), credit(2**40, 100)], memo='Nowhere')


def test_entry_with_unequal_debits_and_credits_is_refused(casper, basil):
    entries = JournalEntry.objects.count()

    with pytest.raises(UnbalancedEntry):
        ledger.post_entry([debit(basil.pk, 10000), credit(casper.pk, 9999)], memo='Off by one')

    assert JournalEntry.objects.count() == entries
    assert balances(casper, basil) == [100000, 65025]


def test_an_entry_in_two_currencies_needs_a_rate_and_must_balance_at_it(casper):
    euros = Account.objects.create(name='Euros', currency='EUR')
    lines = [debit(euros.pk, 10000), credit(casper.pk, 10000)]

    # The books are in dollars; without a rate the euro line has no value in them.
    with pytest.raises(RateNotFound):
        ledger.post_entry(lines, memo='Free conversion')

    # With one, 100.00 euros are 110.00 dollars, and the entry is 10.00 out.
    rates.set_rate('EUR', 'USD', timezone.localdate(), Decimal('1.10'))
    with pytest.raises(UnbalancedEntry, match='base currency'):
        ledger.post_entry(lines, memo='Free conversion')
    ledger.post_entry([debit(euros.pk, 10000), credit(casper.pk, 11000)], memo='At the rate')


@pytest.mark.django_db(transaction=True)
def test_database_refuses_an_unbalanced_entry_at_commit(casper, basil):
    entries = JournalEntry.objects.count()

    with pytest.raises(IntegrityError, match='does not balance'):
        with transaction.atomic():
            insert_entry((basil, 10000, 0), (casper, 0, 9999))
            # Nothing has refused it yet: the trigger is deferred to commit.
            assert JournalEntry.objects.count() == entries + 1

    assert JournalEntry.objects.count() == entries


@pytest.mark.django_db(transaction=True)
def test_database_refuses_an_entry_with_fewer_than_two_lines(casper):
    with pytest.raises(IntegrityError, match='fewer than two lines'):
        JournalEntry.objects.create(entry_date=timezone.localdate(), memo='Empty')

    assert not JournalEntry.objects.filter(memo='Empty').exists()


def test_database_refuses_a_line_with_both_sides_or_neither(casper, basil):
    for debit_minor, credit_minor in [(100, 100), (0, 0)]:
        with pytest.raises(IntegrityError, match='journal_line_has_exactly_one_side'):
            with transaction.atomic():
                insert_entry((basil, debit_minor, credit_minor), (casper, 0, 100))


# Immutability


@pytest.mark.django_db(transaction=True)
def test_posted_entry_and_lines_cannot_be_updated_or_deleted(casper, basil):
    entry = transfer(casper.pk, basil.pk, 10000).entry
    line = entry.lines.first()

    attempts = [
        lambda: JournalLine.objects.filter(pk=line.pk).update(debit_minor=1),
        lambda: JournalLine.objects.filter(pk=line.pk)._raw_delete(using='default'),
        lambda: JournalEntry.objects.filter(pk=entry.pk).update(memo='Rewritten'),
        lambda: JournalEntry.objects.filter(pk=entry.pk)._raw_delete(using='default'),
    ]
    for attempt in attempts:
        with pytest.raises(IntegrityError, match='the journal is append-only'):
            attempt()

    entry.refresh_from_db()
    assert entry.memo == f'Transfer from account {casper.pk} to account {basil.pk}'
    assert lines_of(entry) == [(basil.pk, 10000, 0), (casper.pk, 0, 10000)]


@pytest.mark.django_db(transaction=True)
def test_lines_cannot_be_added_to_a_posted_entry(casper, basil):
    entry = transfer(casper.pk, basil.pk, 10000).entry

    # A balanced pair, so the balance trigger would let it through.
    with pytest.raises(IntegrityError, match='lines cannot be added'):
        with transaction.atomic():
            JournalLine.objects.create(entry=entry, account=basil, debit_minor=500, currency='USD')
            JournalLine.objects.create(entry=entry, account=casper, credit_minor=500, currency='USD')

    assert len(lines_of(entry)) == 2


@pytest.mark.django_db(transaction=True)
def test_an_entry_can_be_posted_inside_a_savepoint(casper, basil):
    with transaction.atomic():
        with transaction.atomic():
            record = transfer(casper.pk, basil.pk, 10000)

    assert len(lines_of(record.entry)) == 2


# Reversal


def test_reversal_creates_a_linked_entry_with_flipped_lines(casper, basil):
    entry = transfer(casper.pk, basil.pk, 10000).entry

    reversal = ledger.reverse_entry(entry.pk)

    assert reversal.reverses == entry
    assert entry.reversed_by == reversal
    assert lines_of(reversal) == [(basil.pk, 0, 10000), (casper.pk, 10000, 0)]
    assert reversal.memo == f'Reversal of entry {entry.pk}: {entry.memo}'
    assert balances(casper, basil) == [100000, 65025]
    assert ledger.accounts_out_of_balance() == []


def test_an_entry_is_reversed_at_most_once(casper, basil):
    entry = transfer(casper.pk, basil.pk, 10000).entry
    ledger.reverse_entry(entry.pk)

    with pytest.raises(EntryAlreadyReversed):
        ledger.reverse_entry(entry.pk)

    assert balances(casper, basil) == [100000, 65025]
    # The service's check aside, the database holds the rule.
    with pytest.raises(IntegrityError, match='reverses_id'):
        with transaction.atomic():
            JournalEntry.objects.create(entry_date=timezone.localdate(), memo='Again', reverses=entry)


def test_reversal_is_refused_when_the_money_has_moved_on(casper, basil):
    empty = open_account('Empty')
    entry = transfer(casper.pk, empty.pk, 10000).entry
    transfer(empty.pk, basil.pk, 10000)

    with pytest.raises(InsufficientFunds):
        ledger.reverse_entry(entry.pk)

    assert not JournalEntry.objects.filter(reverses=entry).exists()


def test_reversal_of_an_unknown_entry():
    with pytest.raises(EntryNotFound):
        ledger.reverse_entry(2**40)


@pytest.mark.django_db(transaction=True)
def test_eight_concurrent_reversals_of_one_entry_post_one(casper, basil):
    entry = transfer(casper.pk, basil.pk, 10000).entry
    start = threading.Barrier(8, timeout=10)
    outcomes = []

    def reverse():
        try:
            start.wait()
            ledger.reverse_entry(entry.pk)
            outcomes.append('reversed')
        except EntryAlreadyReversed:
            outcomes.append('refused')
        finally:
            connection.close()

    threads = [threading.Thread(target=reverse, daemon=True) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert sorted(outcomes) == ['refused'] * 7 + ['reversed']
    assert balances(casper, basil) == [100000, 65025]
    assert ledger.accounts_out_of_balance() == []


# Balances are the sum of the lines


@settings(max_examples=50, deadline=None)
@given(
    st.lists(
        st.tuples(st.integers(0, 3), st.integers(0, 3), st.integers(1, 1500)),
        max_size=25,
    )
)
def test_account_balance_equals_sum_of_its_lines(moves):
    # One savepoint per example, rolled back, so each starts from nothing.
    with transaction.atomic():
        accounts = [open_account(f'Account {number}', balance_minor=1000) for number in range(4)]
        made = 0
        for source, destination, amount_minor in moves:
            if source == destination:
                continue
            try:
                transfer(accounts[source].pk, accounts[destination].pk, amount_minor)
                made += 1
            except InsufficientFunds:
                pass

        report = ledger.trial_balance()
        assert ledger.accounts_out_of_balance() == []
        assert report['balanced']
        assert sum(balances(*accounts)) == 4000
        assert all(balance >= 0 for balance in balances(*accounts))
        assert Transfer.objects.count() == made
        # Give the deferred balance trigger its say before the rollback.
        with connection.cursor() as cursor:
            cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
            cursor.execute('SET CONSTRAINTS ALL DEFERRED')
        transaction.set_rollback(True)


def test_trial_balance_debits_equal_credits(casper, basil):
    rates.set_rate('EUR', 'USD', timezone.localdate(), Decimal('1.10'))
    euros = open_account('Euros', currency='EUR', balance_minor=5000)
    transfer(casper.pk, basil.pk, 10000)
    ledger.reverse_entry(transfer(basil.pk, casper.pk, 2500).entry_id)

    report = ledger.trial_balance()

    assert report['balanced']
    assert report['totals'] == [
        {'entity': default_entity().pk, 'currency': 'EUR', 'debit_minor': 5000, 'credit_minor': 5000},
        {'entity': default_entity().pk, 'currency': 'USD', 'debit_minor': 180025, 'credit_minor': 180025},
    ]
    # The books balance in the base currency: the euros are in there at 1.10.
    assert report['base_totals'] == [
        {'entity': default_entity().pk, 'currency': 'USD', 'debit_base': 185525, 'credit_base': 185525},
    ]
    by_id = {account.pk: account for account in report['accounts']}
    assert ledger.balance_from_lines(by_id[casper.pk]) == 90000
    assert ledger.balance_from_lines(by_id[euros.pk]) == 5000


def test_verify_ledger_command_reports_a_balance_that_drifted(casper, basil, capsys):
    call_command('verify_ledger')
    assert 'The ledger is sound.' in capsys.readouterr().out

    # What the ledger exists to prevent: a balance written without an entry.
    Account.objects.filter(pk=casper.pk).update(balance_minor=123)

    with pytest.raises(CommandError, match=f'account {casper.pk}: balance_minor is 123, the lines give 100000'):
        call_command('verify_ledger')
