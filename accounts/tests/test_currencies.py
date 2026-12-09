"""
More than one currency: decimal places, rates, entries that carry a base
amount, exchange, revaluation, and a group of entities reported as one.
"""

import datetime
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from accounts import fx, ledger, periods, rates, receivables
from accounts.errors import InvalidExchange, RateNotFound
from accounts.ledger import credit, debit
from accounts.models import Account, Currency, JournalEntry, JournalLine, Party, default_entity
from accounts.tests.conftest import client_for, make_user
from accounts.usecases import create_entity, intercompany_transfer, open_account

pytestmark = pytest.mark.django_db

TODAY = timezone.localdate()
JAN_1, JAN_31, FEB_28 = datetime.date(2026, 1, 1), datetime.date(2026, 1, 31), datetime.date(2026, 2, 28)


@pytest.fixture
def eur_at_110(db):
    return rates.set_rate('EUR', 'USD', JAN_1, Decimal('1.10'))


@pytest.fixture
def euros(eur_at_110):
    """A euro bank account of the main entity, whose books are in dollars."""
    return open_account('Euro bank', currency='EUR')


def base(account):
    """What the books carry an account at, in the base currency, as a net debit."""
    totals = ledger.with_line_totals(Account.objects.filter(pk=account.pk)).get()
    return totals.debit_base - totals.credit_base


def balance(account):
    return Account.objects.get(pk=account.pk).balance_minor


# Decimal places and rates


def test_a_currency_has_two_decimal_places_unless_known_otherwise():
    assert [rates.exponent(code) for code in ('USD', 'EUR', 'JPY', 'BHD', 'XYZ')] == [2, 2, 0, 3, 2]

    Currency.objects.create(code='XYZ', exponent=4)
    assert rates.exponent('XYZ') == 4


def test_the_rate_of_a_date_is_the_latest_on_or_before_it(eur_at_110):
    rates.set_rate('EUR', 'USD', JAN_31, Decimal('1.20'))

    assert rates.rate('EUR', 'USD', JAN_1) == Decimal('1.10')
    assert rates.rate('EUR', 'USD', JAN_31 - datetime.timedelta(1)) == Decimal('1.10')
    assert rates.rate('EUR', 'USD', FEB_28) == Decimal('1.20')
    assert rates.rate('USD', 'USD', JAN_1) == 1
    # Stored one way, usable the other.
    assert rates.rate('USD', 'EUR', JAN_1) == 1 / Decimal('1.10')
    with pytest.raises(RateNotFound, match='on or before 2025-12-31'):
        rates.rate('EUR', 'USD', JAN_1 - datetime.timedelta(1))
    with pytest.raises(RateNotFound):
        rates.rate('EUR', 'GBP', JAN_31)

    # The same pair and date again replaces the rate.
    rates.set_rate('EUR', 'USD', JAN_31, Decimal('1.25'))
    assert rates.rate('EUR', 'USD', FEB_28) == Decimal('1.25')


@pytest.mark.parametrize(
    'amount, source, target, rate, expected',
    [
        (10000, 'EUR', 'USD', '1.10', 11000),
        (1, 'EUR', 'USD', '1.10', 1),
        (5, 'EUR', 'USD', '1.10', 6),  # 5.5 rounds to the even neighbour
        (15, 'EUR', 'USD', '1.10', 16),  # 16.5 too
        (-10000, 'EUR', 'USD', '1.10', -11000),
        (1000, 'JPY', 'USD', '0.0065', 650),  # 1,000 yen (no minor unit) is 6.50 dollars
        (650, 'USD', 'JPY', '153.8', 1000),  # 6.50 dollars is 999.7 yen
        (1000, 'BHD', 'USD', '2.65', 265),  # 1.000 dinar (three places) is 2.65 dollars
        (0, 'EUR', 'USD', '1.10', 0),
    ],
)
def test_conversion_respects_decimal_places_and_rounds_half_to_even(amount, source, target, rate, expected):
    assert rates.convert(amount, source, target, TODAY, at=Decimal(rate)) == expected


# Entries in a foreign currency


def test_a_line_in_a_foreign_currency_carries_its_base_amount(euros, casper):
    entry = ledger.post_entry([debit(euros.pk, 10000), credit(casper.pk, 11000)], memo='Bought euros')

    stored = {line.account_id: line for line in entry.lines.all()}
    # 100.00 euros, carried at 110.00 dollars.
    assert (stored[euros.pk].debit_minor, stored[euros.pk].debit_base, stored[euros.pk].credit_base) == (
        10000,
        11000,
        0,
    )
    # A line in the base currency stores no base amount: it is the amount.
    assert (stored[casper.pk].credit_minor, stored[casper.pk].debit_base, stored[casper.pk].credit_base) == (
        11000,
        None,
        None,
    )
    assert (balance(euros), base(euros), balance(casper)) == (10000, 11000, 89000)
    assert ledger.accounts_out_of_balance() == []
    assert ledger.trial_balance()['balanced']


def test_an_entry_entirely_in_a_foreign_currency_balances_despite_rounding(eur_at_110):
    rates.set_rate('EUR', 'USD', JAN_31, Decimal('1.0837'))
    bank = open_account('Euro bank', currency='EUR')
    sales = open_account('Euro sales', currency='EUR', type='revenue')
    fees = open_account('Euro fees', currency='EUR', type='expense')

    # 0.33 and 0.34 euros convert to 0.36 and 0.37 dollars; 0.67 converts to 0.73.
    entry = ledger.post_entry(
        [debit(bank.pk, 33), debit(fees.pk, 34), credit(sales.pk, 67)], memo='Sale less a fee', entry_date=JAN_31
    )

    lines = list(entry.lines.order_by('pk').values_list('debit_base', 'credit_base'))
    assert sum(debit for debit, _ in lines) == sum(credit for _, credit in lines) == 73
    assert lines == [(36, 0), (37, 0), (0, 73)]

    # Three thirds of a cent: each rounds to nothing or one, and the largest line takes the difference.
    rates.set_rate('EUR', 'USD', FEB_28, Decimal('1.5'))
    entry = ledger.post_entry(
        [debit(bank.pk, 1), debit(fees.pk, 1), debit(fees.pk, 1), credit(sales.pk, 3)], memo='Thirds', entry_date=FEB_28
    )
    lines = list(entry.lines.order_by('pk').values_list('debit_base', 'credit_base'))
    assert sum(debit for debit, _ in lines) == sum(credit for _, credit in lines)


def test_a_reversal_undoes_the_original_base_amounts_not_todays(euros, casper):
    entry = ledger.post_entry([debit(euros.pk, 10000), credit(casper.pk, 11000)], memo='Bought euros', entry_date=JAN_1)
    rates.set_rate('EUR', 'USD', TODAY, Decimal('1.50'))

    reversal = ledger.reverse_entry(entry.pk)

    assert set(reversal.lines.values_list('account_id', 'credit_minor', 'credit_base')) >= {(euros.pk, 10000, 11000)}
    assert (balance(euros), base(euros), balance(casper)) == (0, 0, 100000)


@pytest.mark.django_db(transaction=True)
def test_database_refuses_an_entry_that_does_not_balance_in_the_base_currency(euros, casper):
    with pytest.raises(IntegrityError, match='does not balance'):
        with transaction.atomic():
            entry = JournalEntry.objects.create(entry_date=TODAY, memo='Written directly')
            # 100.00 euros said to be worth 110.00 dollars, against 100.00 dollars.
            JournalLine.objects.create(
                entry=entry, account=euros, debit_minor=10000, currency='EUR', debit_base=11000, credit_base=0
            )
            JournalLine.objects.create(entry=entry, account=casper, credit_minor=10000, currency='USD')


def test_database_refuses_a_line_on_both_sides_across_the_two_currencies(euros, casper):
    with pytest.raises(IntegrityError, match='journal_line_has_exactly_one_side'):
        with transaction.atomic():
            entry = JournalEntry.objects.create(entry_date=TODAY, memo='Written directly')
            JournalLine.objects.create(
                entry=entry, account=euros, debit_minor=100, currency='EUR', debit_base=0, credit_base=110
            )
    with pytest.raises(IntegrityError, match='journal_line_base_both_or_neither'):
        with transaction.atomic():
            entry = JournalEntry.objects.create(entry_date=TODAY, memo='Written directly')
            JournalLine.objects.create(entry=entry, account=euros, debit_minor=100, currency='EUR', debit_base=110)


# Exchange


def test_an_exchange_moves_two_currencies_and_balances_in_the_base(euros, casper):
    # The bank gave 1.12 dollars to the euro, not the book rate of 1.10.
    entry = fx.exchange(casper.pk, euros.pk, 11200, 10000)

    assert set(entry.lines.values_list('account_id', 'debit_minor', 'credit_minor')) == {
        (euros.pk, 10000, 0),
        (casper.pk, 0, 11200),
    }
    # Both lines carry what was paid in the base currency.
    assert (balance(casper), balance(euros), base(euros)) == (88800, 10000, 11200)
    assert ledger.trial_balance()['balanced']

    back = fx.exchange(euros.pk, casper.pk, 4000, 4600)
    assert (balance(euros), base(euros), balance(casper)) == (6000, 11200 - 4600, 93400)
    assert back.memo == 'Exchange of EUR for USD'


def test_exchange_refusals(euros, casper, basil):
    other = create_entity('SUB', 'Subsidiary')
    foreign = open_account('Sub euros', currency='EUR', entity=other.pk)
    loan = open_account('Euro loan', currency='EUR', type='liability')

    for arguments, message in [
        ((casper.pk, basil.pk, 100, 100), 'same currency'),
        ((casper.pk, foreign.pk, 100, 100), 'different entities'),
        ((casper.pk, casper.pk, 100, 100), 'two different accounts'),
        ((casper.pk, euros.pk, 0, 100), 'positive integers'),
    ]:
        with pytest.raises(InvalidExchange, match=message):
            fx.exchange(*arguments)
    with pytest.raises(ledger.InsufficientFunds):
        fx.exchange(euros.pk, casper.pk, 1, 1)
    with pytest.raises(fx.NotAnAssetAccount):
        fx.exchange(casper.pk, loan.pk, 100, 100)
    assert balance(casper) == 100000


# Revaluation


def test_revaluation_brings_foreign_balances_to_the_rate_of_the_day(euros, casper):
    ledger.post_entry([debit(euros.pk, 10000), credit(casper.pk, 11000)], memo='Bought euros', entry_date=JAN_1)
    loan = open_account('Euro loan', currency='EUR', type='liability')
    ledger.post_entry([debit(euros.pk, 5000), credit(loan.pk, 5000)], memo='Borrowed euros', entry_date=JAN_1)
    rates.set_rate('EUR', 'USD', JAN_31, Decimal('1.20'))
    user = make_user('controller')

    entry = fx.revalue(default_entity().pk, as_of=JAN_31, posted_by=user)

    gain, loss = Account.objects.get(code='FX-GAIN'), Account.objects.get(code='FX-LOSS')
    # 150.00 euros: carried at 165.00, now worth 180.00. The loan of 50.00: carried at 55.00, now 60.00.
    assert (entry.entry_date, entry.posted_by) == (JAN_31, user)
    assert set(entry.lines.values_list('account_id', 'debit_minor', 'credit_minor', 'debit_base', 'credit_base')) == {
        (euros.pk, 0, 0, 1500, 0),
        (loan.pk, 0, 0, 0, 500),
        (gain.pk, 0, 1500, None, None),
        (loss.pk, 500, 0, None, None),
    }
    # The balances in euros did not move; what they are worth did.
    assert (balance(euros), balance(loan), base(euros), base(loan)) == (15000, 5000, 18000, -6000)
    assert (balance(gain), balance(loss)) == (1500, 500)
    assert ledger.accounts_out_of_balance() == []
    assert ledger.trial_balance()['balanced']

    # Again at the same rate: nothing to do.
    assert fx.revalue(default_entity().pk, as_of=JAN_31) is None
    # The rate falls back: the gain is given up as a loss.
    rates.set_rate('EUR', 'USD', FEB_28, Decimal('1.10'))
    fx.revalue(default_entity().pk, as_of=FEB_28)
    assert (base(euros), base(loan)) == (16500, -5500)


def test_revaluation_clears_what_a_settled_receivable_left_behind(euros, eur_at_110):
    customer = Party.objects.create(kind='customer', name='Acme GmbH')
    sales = open_account('Euro sales', currency='EUR', type='revenue')
    draft = receivables.create_invoice(
        'receivable',
        customer.pk,
        [{'description': 'Work', 'account': sales.pk, 'amount_minor': 10000}],
        currency='EUR',
        issued_on=JAN_1,
    )
    invoice = receivables.issue_invoice(draft.pk)
    rates.set_rate('EUR', 'USD', JAN_31, Decimal('1.20'))
    receivables.record_payment(
        'receivable', customer.pk, euros.pk, 10000, [{'invoice': invoice.pk, 'amount_minor': 10000}], paid_on=JAN_31
    )
    control = Account.objects.get(code='AR-EUR')
    # Invoiced at 110.00, paid when it was worth 120.00: nothing is owed, and 10.00 is left in the books.
    assert (balance(control), base(control), base(euros)) == (0, -1000, 12000)

    fx.revalue(default_entity().pk, as_of=JAN_31)

    assert (base(control), base(euros), balance(Account.objects.get(code='FX-GAIN'))) == (0, 12000, 1000)
    assert receivables.tie_out() == []


def test_the_year_end_close_empties_foreign_income_accounts_in_both_currencies(euros, eur_at_110):
    sales = open_account('Euro sales', currency='EUR', type='revenue')
    ledger.post_entry([debit(euros.pk, 10000), credit(sales.pk, 10000)], memo='Sale', entry_date=JAN_1)
    rates.set_rate('EUR', 'USD', JAN_31 - datetime.timedelta(10), Decimal('1.30'))
    ledger.post_entry([debit(euros.pk, 10000), credit(sales.pk, 10000)], memo='Sale', entry_date=JAN_31)
    january = periods.create_period('January', JAN_1, JAN_31)

    periods.close_period(january.pk, transfer_income=True)

    retained = Account.objects.get(code='RETAINED-EUR')
    # 200.00 euros of sales, recorded at 110.00 and 130.00 dollars: 240.00 in the books.
    assert (balance(sales), base(sales)) == (0, 0)
    assert (balance(retained), base(retained)) == (20000, -24000)
    assert ledger.trial_balance()['balanced']


# Consolidation


@pytest.fixture
def group(casper, eur_at_110):
    """A dollar parent with a euro subsidiary that it has lent 1,000.00 dollars to."""
    parent = default_entity()
    subsidiary = create_entity('EU', 'Europe GmbH', base_currency='EUR', parent=parent.pk)
    sub_dollars = open_account('EU dollar account', currency='USD', entity=subsidiary.pk)
    sub_euros = open_account('EU euro bank', currency='EUR', entity=subsidiary.pk)
    sales = open_account('EU sales', currency='EUR', entity=subsidiary.pk, type='revenue')
    ledger.post_entry([debit(sub_euros.pk, 50000), credit(sales.pk, 50000)], memo='Sale', entry_date=JAN_1)
    with_transfer = intercompany_transfer(casper.pk, sub_dollars.pk, 50000)
    return {
        'parent': parent,
        'subsidiary': subsidiary,
        'sub_euros': sub_euros,
        'sub_dollars': sub_dollars,
        'sales': sales,
        'transfer': with_transfer,
    }


def test_consolidation_removes_intercompany_balances_and_balances(group, casper):
    report = fx.consolidate(group['parent'].pk)

    assert report['currency'] == 'USD'
    assert report['entities'] == sorted([group['parent'].pk, group['subsidiary'].pk])
    assert report['totals']['debit'] == report['totals']['credit']
    # The loan is a debt of the group to itself: both sides are left out, and they cancel.
    assert sorted(item['code'] for item in report['eliminated']) == ['IC-EU-USD', 'IC-MAIN-USD']
    assert report['elimination_difference'] == 0
    assert not [item for item in report['accounts'] if item['code'] and item['code'].startswith('IC-')]

    by_account = {item['account']: item['debit'] - item['credit'] for item in report['accounts']}
    # The parent's 500.00 moved to the subsidiary: still the group's cash.
    assert by_account[casper.pk] + by_account[group['sub_dollars'].pk] == 100000
    # 500.00 euros of the subsidiary, at 1.10.
    assert (by_account[group['sub_euros'].pk], by_account[group['sales'].pk]) == (55000, -55000)
    assert report['translation_adjustment'] == {'debit': 0, 'credit': 0}


def test_consolidation_translates_at_two_rates_and_reports_the_difference(group):
    rates.set_rate('EUR', 'USD', JAN_31, Decimal('1.20'))

    report = fx.consolidate(group['parent'].pk, as_of=JAN_31)

    by_account = {item['account']: item['debit'] - item['credit'] for item in report['accounts']}
    # The cash is worth today's rate; the sale is worth the rate of the day it was made.
    assert (by_account[group['sub_euros'].pk], by_account[group['sales'].pk]) == (60000, -55000)
    # The 50.00 between them is nobody's income: it is the translation adjustment.
    assert report['translation_adjustment']['credit'] - report['translation_adjustment']['debit'] > 0
    assert report['totals']['debit'] == report['totals']['credit']


def test_consolidation_in_another_currency_and_of_one_entity(group, casper):
    whole = fx.consolidate(group['parent'].pk, currency='EUR')
    alone = fx.consolidate(group['subsidiary'].pk)

    assert (whole['currency'], alone['currency']) == ('EUR', 'EUR')
    assert whole['totals']['debit'] == whole['totals']['credit']
    # Seen alone, the subsidiary's debt to its parent is a real debt and stays.
    assert alone['eliminated'] == []
    assert 'IC-MAIN-USD' in [item['code'] for item in alone['accounts']]
    with pytest.raises(fx.EntityNotFound):
        fx.consolidate(2**40)


# The endpoints


def test_currencies_and_rates_over_the_api(casper):
    controller = client_for(make_user('controller', 'close_periods', 'manage_entities', 'post_entries'))

    assert controller.post(reverse('currency-list'), {'code': 'JPY', 'name': 'Yen', 'exponent': 0}).status_code == 200
    assert controller.post(reverse('currency-list'), {'code': 'JPY', 'exponent': 0}).data['name'] == ''
    assert controller.post(reverse('currency-list'), {'code': 'yen'}).status_code == 400
    assert [row['code'] for row in controller.get(reverse('currency-list')).data['results']] == ['JPY']

    payload = {'from_currency': 'EUR', 'to_currency': 'USD', 'as_of': '2026-01-01', 'rate': '1.10'}
    stored = controller.post(reverse('exchange-rate-list'), payload)
    assert (stored.status_code, Decimal(stored.data['rate'])) == (200, Decimal('1.10'))
    replaced = controller.post(reverse('exchange-rate-list'), {**payload, 'rate': '1.15'})
    assert (replaced.data['id'], Decimal(replaced.data['rate'])) == (stored.data['id'], Decimal('1.15'))
    assert controller.post(reverse('exchange-rate-list'), {**payload, 'to_currency': 'EUR'}).status_code == 400
    assert controller.post(reverse('exchange-rate-list'), {**payload, 'rate': '0'}).status_code == 400
    listed = controller.get(reverse('exchange-rate-list'), {'from_currency': 'EUR'})
    assert len(listed.data['results']) == 1
    assert controller.get(reverse('exchange-rate-list'), {'from_currency': 'GBP'}).data['results'] == []


def test_exchange_revaluation_and_consolidation_over_the_api(casper, eur_at_110):
    controller = client_for(make_user('controller', 'close_periods', 'manage_entities', 'post_entries'))
    euros = controller.post(reverse('account-list'), {'name': 'Euro bank', 'currency': 'EUR'}).data
    main = default_entity().pk

    payload = {
        'from_account': casper.pk,
        'to_account': euros['id'],
        'from_amount_minor': 11000,
        'to_amount_minor': 10000,
    }
    exchanged = controller.post(reverse('exchange'), payload, headers={'Idempotency-Key': 'fx-1'})
    assert controller.post(reverse('exchange'), payload, headers={'Idempotency-Key': 'fx-1'}).json() == exchanged.json()
    assert exchanged.status_code == 201
    lines = {line['account']: line for line in exchanged.data['lines']}
    assert (lines[euros['id']]['debit_minor'], lines[euros['id']]['debit_base']) == (10000, 11000)
    assert (lines[casper.pk]['credit_minor'], lines[casper.pk]['credit_base']) == (11000, 11000)
    same = controller.post(reverse('exchange'), {**payload, 'to_account': casper.pk})
    assert (same.status_code, same.data['code']) == (422, 'invalid_exchange')

    controller.post(
        reverse('exchange-rate-list'),
        {'from_currency': 'EUR', 'to_currency': 'USD', 'as_of': TODAY.isoformat(), 'rate': '1.20'},
    )
    url = reverse('entity-detail', kwargs={'pk': main})
    # As of a day before the exchange there was nothing to revalue.
    assert controller.post(url + '/revalue', {'as_of': '2026-01-31'}).data['entry'] is None
    revalued = controller.post(url + '/revalue')
    assert revalued.status_code == 200 and revalued.data['entry'] is not None
    assert controller.post(url + '/revalue').data['entry'] is None

    report = controller.get(reverse('trial-balance'))
    assert report.data['balanced'] is True
    assert report.data['base_totals'][0]['currency'] == 'USD'
    row = next(row for row in report.data['accounts'] if row['id'] == euros['id'])
    assert (row['debit_minor'], row['debit_base']) == (10000, 12000)

    consolidated = controller.get(url + '/consolidation')
    assert consolidated.status_code == 200
    assert consolidated.data['totals']['debit'] == consolidated.data['totals']['credit']
    unknown = controller.get(url + '/consolidation', {'currency': 'GBP'})
    assert (unknown.status_code, unknown.data['code']) == (422, 'rate_not_found')
    assert controller.get(reverse('entity-detail', kwargs={'pk': 2**40}) + '/consolidation').status_code == 404

    # An entry in a currency with no rate is refused by name.
    pounds = controller.post(reverse('account-list'), {'name': 'Pounds', 'currency': 'GBP', 'balance_minor': 5})
    assert (pounds.status_code, pounds.data['code']) == (422, 'rate_not_found')


def test_who_may_set_rates_and_revalue(api_client):
    main = default_entity().pk
    payload = {'from_currency': 'EUR', 'to_currency': 'USD', 'as_of': '2026-01-01', 'rate': '1.10'}

    assert api_client.get(reverse('exchange-rate-list')).status_code == 200
    assert api_client.post(reverse('exchange-rate-list'), payload).status_code == 403
    assert api_client.post(reverse('currency-list'), {'code': 'JPY'}).status_code == 403
    assert api_client.post(reverse('entity-detail', kwargs={'pk': main}) + '/revalue').status_code == 403
    assert api_client.get(reverse('entity-detail', kwargs={'pk': main}) + '/consolidation').status_code == 200
