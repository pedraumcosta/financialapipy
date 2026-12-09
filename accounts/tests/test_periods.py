"""
Accounting periods and closed accounts: what a close refuses, what it
posts, and that the database holds the rule against any writer.
"""

import datetime
import threading

import pytest
from django.db import IntegrityError, connection, transaction
from django.urls import reverse

from accounts import ledger, periods
from accounts.ledger import credit, debit
from accounts.models import Account, AccountingPeriod, JournalEntry, JournalLine, PeriodEvent
from accounts.tests.conftest import client_for, make_user
from accounts.usecases import (
    AccountClosed,
    AccountNotEmpty,
    PeriodClosed,
    close_account,
    open_account,
    reopen_account,
    transfer,
)

pytestmark = pytest.mark.django_db

NOV_1, NOV_15, NOV_30 = (datetime.date(2026, 11, day) for day in (1, 15, 30))
DEC_1 = datetime.date(2026, 12, 1)
TIMEOUT = 10


@pytest.fixture
def november(db):
    return periods.create_period('November 2026', NOV_1, NOV_30)


@pytest.fixture
def closer(db):
    return make_user('controller', 'close_periods')


def post(casper, basil, entry_date, amount_minor=100):
    return ledger.post_entry(
        [debit(basil.pk, amount_minor), credit(casper.pk, amount_minor)], memo='Dated', entry_date=entry_date
    )


# Periods


def test_periods_cannot_overlap_or_end_before_they_start(november):
    with pytest.raises(periods.PeriodOverlaps):
        periods.create_period('Late November', NOV_30, DEC_1)
    with pytest.raises(periods.InvalidPeriod):
        periods.create_period('Backwards', DEC_1, NOV_30)

    # Adjacent is fine: the ranges include both ends and share no day.
    periods.create_period('December 2026', DEC_1, datetime.date(2026, 12, 31))
    # The service's check aside, the database holds both rules.
    with pytest.raises(IntegrityError, match='accounting_period_no_overlap'):
        with transaction.atomic():
            AccountingPeriod.objects.create(name='Raw', start_date=NOV_15, end_date=NOV_15)
    with pytest.raises(IntegrityError, match='accounting_period_ends_after_it_starts'):
        with transaction.atomic():
            AccountingPeriod.objects.create(name='Raw', start_date=DEC_1 + datetime.timedelta(60), end_date=DEC_1)


def test_an_open_period_takes_entries_and_a_closed_one_refuses_them(november, casper, basil, closer):
    post(casper, basil, NOV_15)

    closed = periods.close_period(november.pk, closed_by=closer)

    assert closed.is_closed and closed.closed_by == closer
    for day in (NOV_1, NOV_15, NOV_30):
        with pytest.raises(PeriodClosed, match='closed accounting period'):
            post(casper, basil, day)
    # The days around it belong to no period and stay open.
    post(casper, basil, NOV_1 - datetime.timedelta(1))
    post(casper, basil, DEC_1)
    assert ledger.accounts_out_of_balance() == []


def test_a_correction_to_a_closed_period_is_posted_in_an_open_one(november, casper, basil):
    entry = post(casper, basil, NOV_15)
    periods.close_period(november.pk)

    reversal = ledger.reverse_entry(entry.pk)

    # The November entry is untouched; the reversal is dated today.
    assert reversal.entry_date > NOV_30
    assert JournalEntry.objects.get(pk=entry.pk).entry_date == NOV_15
    with pytest.raises(PeriodClosed):
        ledger.reverse_entry(post(casper, basil, DEC_1).pk, entry_date=NOV_15)


def test_database_refuses_an_entry_dated_in_a_closed_period(november, casper, basil):
    periods.close_period(november.pk)

    with pytest.raises(IntegrityError, match='accounting period that contains 2026-11-15 is closed'):
        with transaction.atomic():
            JournalEntry.objects.create(entry_date=NOV_15, memo='Written directly')


def test_closing_twice_and_reopening_an_open_period_are_refused(november):
    with pytest.raises(periods.PeriodNotClosed):
        periods.reopen_period(november.pk)
    periods.close_period(november.pk)
    with pytest.raises(periods.PeriodAlreadyClosed):
        periods.close_period(november.pk)
    with pytest.raises(periods.PeriodNotFound):
        periods.close_period(2**40)


def test_reopening_lets_entries_in_again_and_is_recorded(november, casper, basil, closer):
    periods.close_period(november.pk, closed_by=closer)

    reopened = periods.reopen_period(november.pk, reopened_by=closer)

    assert not reopened.is_closed and reopened.closed_by is None
    post(casper, basil, NOV_15)
    assert list(PeriodEvent.objects.order_by('pk').values_list('action', 'by')) == [
        ('closed', closer.pk),
        ('reopened', closer.pk),
    ]


# The year-end close


@pytest.fixture
def income(casper):
    sales = open_account('Sales', type='revenue')
    rent = open_account('Rent', type='expense')
    ledger.post_entry([debit(casper.pk, 50000), credit(sales.pk, 50000)], memo='Sale', entry_date=NOV_15)
    ledger.post_entry([debit(rent.pk, 20000), credit(casper.pk, 20000)], memo='Rent', entry_date=NOV_15)
    # After the period: must not be swept into its close.
    ledger.post_entry([debit(casper.pk, 700), credit(sales.pk, 700)], memo='December sale', entry_date=DEC_1)
    return sales, rent


def balance(account):
    return Account.objects.get(pk=account.pk).balance_minor


def test_close_with_income_transfer_moves_the_result_to_retained_earnings(november, income, closer):
    sales, rent = income

    closed = periods.close_period(november.pk, closed_by=closer, transfer_income=True)

    retained = Account.objects.get(code='RETAINED-USD')
    entry = closed.closing_entry
    assert (entry.entry_date, entry.posted_by) == (NOV_30, closer)
    lines = set(entry.lines.values_list('account_id', 'debit_minor', 'credit_minor'))
    assert lines == {(sales.pk, 50000, 0), (rent.pk, 0, 20000), (retained.pk, 0, 30000)}
    # November's income is gone from the income accounts; December's stays.
    assert (balance(sales), balance(rent), balance(retained)) == (700, 0, 30000)
    assert ledger.accounts_out_of_balance() == []
    assert ledger.trial_balance()['balanced']


def test_a_loss_is_a_debit_to_retained_earnings(november, casper):
    rent = open_account('Rent', type='expense')
    ledger.post_entry([debit(rent.pk, 20000), credit(casper.pk, 20000)], memo='Rent', entry_date=NOV_15)

    periods.close_period(november.pk, transfer_income=True)

    assert balance(Account.objects.get(code='RETAINED-USD')) == -20000


def test_close_without_income_posts_nothing(november, income):
    entries = JournalEntry.objects.count()

    assert periods.close_period(november.pk).closing_entry is None
    assert JournalEntry.objects.count() == entries

    periods.reopen_period(november.pk)
    empty = periods.create_period('October 2026', datetime.date(2026, 10, 1), datetime.date(2026, 10, 31))
    assert periods.close_period(empty.pk, transfer_income=True).closing_entry is None


def test_reopening_reverses_the_closing_entry_inside_the_period(november, income):
    sales, rent = income
    closing = periods.close_period(november.pk, transfer_income=True).closing_entry

    reopened = periods.reopen_period(november.pk)

    reversal = JournalEntry.objects.get(reverses=closing)
    assert reversal.entry_date == NOV_30
    assert reopened.closing_entry is None
    assert (balance(sales), balance(rent), balance(Account.objects.get(code='RETAINED-USD'))) == (50700, 20000, 0)
    # And it can be closed again, with a new closing entry.
    again = periods.close_period(november.pk, transfer_income=True).closing_entry
    assert again.pk not in (closing.pk, reversal.pk)
    assert (balance(sales), balance(rent)) == (700, 0)
    assert ledger.accounts_out_of_balance() == []


# A close and a posting at the same moment


@pytest.mark.django_db(transaction=True)
def test_a_close_waits_for_a_posting_in_flight_and_the_posting_is_inside_it(november, casper, basil):
    posted = threading.Event()
    commit = threading.Event()
    outcome = {}

    def post_and_hold_the_commit():
        try:
            with transaction.atomic():
                outcome['entry'] = post(casper, basil, NOV_15)
                posted.set()
                commit.wait(TIMEOUT)
        finally:
            connection.close()

    def close():
        try:
            outcome['closed'] = periods.close_period(november.pk)
        finally:
            connection.close()

    poster = threading.Thread(target=post_and_hold_the_commit, daemon=True)
    closer_thread = threading.Thread(target=close, daemon=True)
    poster.start()
    assert posted.wait(TIMEOUT)
    closer_thread.start()
    try:
        # The close is waiting for the advisory lock the posting holds.
        deadline = datetime.datetime.now() + datetime.timedelta(seconds=TIMEOUT)
        while datetime.datetime.now() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(
                    'SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()'
                    " AND wait_event_type = 'Lock' AND wait_event = 'advisory'"
                )
                if cursor.fetchone()[0] == 1:
                    break
        else:
            pytest.fail('the close never waited')
        assert not AccountingPeriod.objects.get(pk=november.pk).is_closed
    finally:
        commit.set()
        poster.join(TIMEOUT)
        closer_thread.join(TIMEOUT)

    # The posting committed first, inside the period, and then the period closed.
    assert AccountingPeriod.objects.get(pk=november.pk).is_closed
    assert JournalEntry.objects.filter(pk=outcome['entry'].pk, entry_date=NOV_15).exists()
    with pytest.raises(PeriodClosed):
        post(casper, basil, NOV_15)


# Closed accounts


def test_a_closed_account_keeps_its_history_and_takes_no_lines(casper, basil):
    transfer(casper.pk, basil.pk, 100000)

    closed = close_account(casper.pk)

    assert closed.closed_at is not None
    assert casper.lines.count() == 2
    with pytest.raises(AccountClosed):
        transfer(basil.pk, casper.pk, 100)
    with pytest.raises(IntegrityError, match='account .* is closed'):
        with transaction.atomic():
            entry = JournalEntry.objects.create(entry_date=DEC_1, memo='Written directly')
            JournalLine.objects.create(entry=entry, account=casper, debit_minor=5, currency='USD')
    # It still appears in the trial balance.
    assert casper.pk in [account.pk for account in ledger.trial_balance()['accounts']]

    reopen_account(casper.pk)
    transfer(basil.pk, casper.pk, 100)


def test_an_account_that_holds_money_cannot_be_closed(casper):
    with pytest.raises(AccountNotEmpty):
        close_account(casper.pk)


# The endpoints


def test_period_endpoints(casper, basil, closer):
    client = client_for(closer)
    created = client.post(reverse('period-list'), {'name': 'November 2026', 'start_date': NOV_1, 'end_date': NOV_30})
    assert created.status_code == 201
    url = reverse('period-detail', kwargs={'pk': created.data['id']})

    overlap = client.post(reverse('period-list'), {'name': 'Again', 'start_date': NOV_15, 'end_date': DEC_1})
    assert (overlap.status_code, overlap.data['code']) == (409, 'period_overlaps')

    closed = client.post(url + '/close', {'transfer_income': True})
    assert closed.status_code == 200
    assert (closed.data['closed_by'], closed.data['closing_entry']) == (closer.pk, None)
    assert client.get(url).data['closed_at'] is not None
    assert client.get(reverse('period-list')).data['results'][0]['id'] == created.data['id']
    assert client.post(url + '/close').data['code'] == 'period_already_closed'

    bookkeeper = client_for(make_user('poster', 'post_entries'))
    refused = bookkeeper.post(
        reverse('entry-list'),
        {
            'memo': 'Late',
            'entry_date': NOV_15,
            'lines': [{'account': basil.pk, 'debit_minor': 5}, {'account': casper.pk, 'credit_minor': 5}],
        },
    )
    assert (refused.status_code, refused.data['code']) == (409, 'period_closed')

    assert client.post(url + '/reopen').data['closed_at'] is None
    assert client.post(url + '/reopen').data['code'] == 'period_not_closed'
    assert client.get(reverse('period-detail', kwargs={'pk': 2**40})).data['code'] == 'period_not_found'


def test_closing_periods_is_its_own_permission(november, casper):
    bookkeeper = client_for(make_user('poster', 'post_entries', 'reverse_entries'))
    url = reverse('period-detail', kwargs={'pk': november.pk})

    assert bookkeeper.get(url).status_code == 200
    assert bookkeeper.post(url + '/close').status_code == 403
    assert bookkeeper.post(reverse('period-list'), {}).status_code == 403


def test_account_close_and_reopen_endpoints(api_client, casper, basil):
    url = reverse('account-detail', kwargs={'pk': casper.pk})
    assert api_client.post(url + '/close').data['code'] == 'account_not_empty'
    transfer(casper.pk, basil.pk, 100000)

    assert api_client.post(url + '/close').data['closed_at'] is not None
    refused = api_client.post(
        reverse('transfer-list'), {'from_account': basil.pk, 'to_account': casper.pk, 'amount_minor': 1}
    )
    assert (refused.status_code, refused.data['code']) == (409, 'account_closed')
    assert api_client.post(url + '/reopen').data['closed_at'] is None
