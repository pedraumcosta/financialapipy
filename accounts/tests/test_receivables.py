"""
Receivables and payables: documents, payments, aging, and the rule that the
subledger and the ledger agree.
"""

import datetime
import threading

import pytest
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.urls import reverse
from django.utils import timezone

from accounts import ledger, periods, receivables
from accounts.errors import (
    AccountForbidden,
    InvalidInvoice,
    InvalidPayment,
    InvoiceHasPayments,
    InvoiceNotDraft,
    InvoiceNotOpen,
    PaymentAlreadyVoided,
    PaymentExceedsInvoice,
    PeriodClosed,
)
from accounts.ledger import credit, debit
from accounts.models import Account, Invoice, JournalEntry, Party
from accounts.tests.conftest import make_user
from accounts.usecases import open_account

pytestmark = pytest.mark.django_db

TODAY = timezone.localdate()
RECEIVABLE, PAYABLE = 'receivable', 'payable'
TIMEOUT = 10


@pytest.fixture
def sales(db):
    return open_account('Sales', type='revenue')


@pytest.fixture
def rent(db):
    return open_account('Rent', type='expense')


@pytest.fixture
def acme(db):
    return Party.objects.create(kind='customer', name='Acme')


@pytest.fixture
def landlord(db):
    return Party.objects.create(kind='vendor', name='Landlord')


def balance(code_or_account):
    account = code_or_account if isinstance(code_or_account, Account) else Account.objects.get(code=code_or_account)
    return Account.objects.get(pk=account.pk).balance_minor


def issued_invoice(party, account, *amounts, kind=RECEIVABLE, **keywords):
    draft = receivables.create_invoice(
        kind,
        party.pk,
        [{'description': 'Work', 'account': account.pk, 'amount_minor': amount} for amount in amounts],
        **keywords,
    )
    return receivables.issue_invoice(draft.pk)


def pay(invoice, bank, amount, **keywords):
    return receivables.record_payment(
        invoice.kind, invoice.party_id, bank.pk, amount, [{'invoice': invoice.pk, 'amount_minor': amount}], **keywords
    )


# Documents


def test_a_draft_posts_nothing_and_issuing_posts_one_entry(acme, sales):
    consulting = open_account('Consulting', type='revenue')
    entries = JournalEntry.objects.count()
    draft = receivables.create_invoice(
        RECEIVABLE,
        acme.pk,
        [
            {'description': 'Licences', 'account': sales.pk, 'amount_minor': 30000},
            {'description': 'Setup', 'account': consulting.pk, 'amount_minor': 12000},
        ],
    )
    assert (draft.status, draft.total_minor, draft.number, draft.entry) == ('draft', 42000, None, None)
    assert JournalEntry.objects.count() == entries

    user = make_user('clerk')
    invoice = receivables.issue_invoice(draft.pk, user=user)

    assert (invoice.status, invoice.number, invoice.issued_on) == ('open', 1, TODAY)
    assert invoice.due_on == TODAY + datetime.timedelta(days=30)
    control = Account.objects.get(code='AR-USD')
    assert set(invoice.entry.lines.values_list('account_id', 'debit_minor', 'credit_minor')) == {
        (control.pk, 42000, 0),
        (sales.pk, 0, 30000),
        (consulting.pk, 0, 12000),
    }
    assert (invoice.entry.memo, invoice.entry.posted_by) == ('Invoice 1 to Acme', user)
    assert (balance('AR-USD'), balance(sales)) == (42000, 30000)
    assert receivables.tie_out() == []
    with pytest.raises(InvoiceNotDraft):
        receivables.issue_invoice(invoice.pk)


def test_a_bill_credits_accounts_payable(landlord, rent):
    bill = issued_invoice(landlord, rent, 90000, kind=PAYABLE, reference='INV-778')

    control = Account.objects.get(code='AP-USD')
    assert (bill.number, bill.entry.memo) == (None, 'Bill INV-778 from Landlord')
    assert set(bill.entry.lines.values_list('account_id', 'debit_minor', 'credit_minor')) == {
        (rent.pk, 90000, 0),
        (control.pk, 0, 90000),
    }
    assert (control.type, balance('AP-USD'), balance(rent)) == ('liability', 90000, 90000)
    assert receivables.tie_out() == []


@pytest.mark.parametrize(
    'change, message',
    [
        ({'lines': []}, 'at least one line'),
        ({'party': 'vendor'}, 'is for a customer'),
        ({'account': 'expense'}, 'goes to an revenue account'),
        ({'amount': 0}, 'positive integer'),
        ({'currency': 'EUR'}, 'is in USD'),
        ({'due_on': TODAY - datetime.timedelta(1), 'issued_on': TODAY}, 'before issued_on'),
    ],
)
def test_a_draft_that_makes_no_sense_is_refused(acme, landlord, sales, rent, change, message):
    party = landlord if change.get('party') == 'vendor' else acme
    account = rent if change.get('account') == 'expense' else sales
    lines = change.get('lines', [{'description': 'x', 'account': account.pk, 'amount_minor': change.get('amount', 5)}])
    keywords = {key: change[key] for key in ('currency', 'due_on', 'issued_on') if key in change}

    with pytest.raises(InvalidInvoice, match=message):
        receivables.create_invoice(RECEIVABLE, party.pk, lines, **keywords)
    assert not Invoice.objects.exists()


def test_invoice_numbers_have_no_gaps(acme, sales):
    first = issued_invoice(acme, sales, 100)
    draft = receivables.create_invoice(
        RECEIVABLE,
        acme.pk,
        [{'description': 'x', 'account': sales.pk, 'amount_minor': 100}],
        issued_on=datetime.date(2026, 11, 5),
    )
    november = periods.create_period('November', datetime.date(2026, 11, 1), datetime.date(2026, 11, 30))
    periods.close_period(november.pk)

    # This one takes number 2 and then fails to post: the number goes back.
    with pytest.raises(PeriodClosed):
        receivables.issue_invoice(draft.pk)

    third = issued_invoice(acme, sales, 100)
    assert (first.number, third.number) == (1, 2)
    assert Invoice.objects.get(pk=draft.pk).status == 'draft'


@pytest.mark.django_db(transaction=True)
def test_twelve_invoices_issued_at_once_get_twelve_consecutive_numbers(acme, sales):
    drafts = [
        receivables.create_invoice(
            RECEIVABLE, acme.pk, [{'description': 'x', 'account': sales.pk, 'amount_minor': 100}]
        )
        for _ in range(12)
    ]
    start = threading.Barrier(len(drafts), timeout=TIMEOUT)

    def issue(draft):
        try:
            start.wait()
            receivables.issue_invoice(draft.pk)
        finally:
            connection.close()

    threads = [threading.Thread(target=issue, args=(draft,), daemon=True) for draft in drafts]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(TIMEOUT)

    assert sorted(Invoice.objects.values_list('number', flat=True)) == list(range(1, 13))
    assert balance('AR-USD') == 1200


def test_nobody_posts_to_a_control_account_by_hand(acme, sales, casper):
    issued_invoice(acme, sales, 100)
    control = Account.objects.get(code='AR-USD')

    with pytest.raises(AccountForbidden):
        ledger.post_entry(
            [debit(casper.pk, 100), credit(control.pk, 100)],
            memo='By hand',
            posted_by=make_user('poster', 'post_entries'),
        )
    assert receivables.tie_out() == []


# Payments


def test_a_payment_in_full_and_one_in_part(acme, sales, casper):
    first, second = issued_invoice(acme, sales, 30000), issued_invoice(acme, sales, 20000)

    payment = receivables.record_payment(
        RECEIVABLE,
        acme.pk,
        casper.pk,
        35000,
        [{'invoice': first.pk, 'amount_minor': 30000}, {'invoice': second.pk, 'amount_minor': 5000}],
    )

    control = Account.objects.get(code='AR-USD')
    assert set(payment.entry.lines.values_list('account_id', 'debit_minor', 'credit_minor')) == {
        (casper.pk, 35000, 0),
        (control.pk, 0, 35000),
    }
    first.refresh_from_db(), second.refresh_from_db()
    assert (first.status, first.paid_minor, first.outstanding_minor) == ('paid', 30000, 0)
    assert (second.status, second.paid_minor, second.outstanding_minor) == ('open', 5000, 15000)
    assert (balance('AR-USD'), balance(casper)) == (15000, 135000)
    assert receivables.tie_out() == []
    assert ledger.accounts_out_of_balance() == []


def test_paying_a_bill_takes_money_out_of_the_bank(landlord, rent, casper):
    bill = issued_invoice(landlord, rent, 90000, kind=PAYABLE)

    pay(bill, casper, 90000)

    assert (balance('AP-USD'), balance(casper)) == (0, 10000)
    assert Invoice.objects.get(pk=bill.pk).status == 'paid'
    assert receivables.tie_out() == []


def test_payments_that_do_not_add_up_or_do_not_belong_are_refused(acme, landlord, sales, rent, casper):
    invoice = issued_invoice(acme, sales, 30000)
    other = Party.objects.create(kind='customer', name='Other')
    draft = receivables.create_invoice(
        RECEIVABLE, acme.pk, [{'description': 'x', 'account': sales.pk, 'amount_minor': 5}]
    )
    bill = issued_invoice(landlord, rent, 500, kind=PAYABLE)

    def attempt(amount, applications, party=acme, kind=RECEIVABLE):
        return receivables.record_payment(kind, party.pk, casper.pk, amount, applications)

    with pytest.raises(InvalidPayment, match='total 29999'):
        attempt(30000, [{'invoice': invoice.pk, 'amount_minor': 29999}])
    with pytest.raises(InvalidPayment, match='at least one'):
        attempt(30000, [])
    with pytest.raises(InvalidPayment, match='listed twice'):
        attempt(2, [{'invoice': invoice.pk, 'amount_minor': 1}, {'invoice': invoice.pk, 'amount_minor': 1}])
    with pytest.raises(InvalidPayment, match='not a receivable of party'):
        attempt(5, [{'invoice': invoice.pk, 'amount_minor': 5}], party=other)
    with pytest.raises(InvalidPayment, match='not a receivable'):
        attempt(5, [{'invoice': bill.pk, 'amount_minor': 5}])
    with pytest.raises(InvoiceNotOpen):
        attempt(5, [{'invoice': draft.pk, 'amount_minor': 5}])
    with pytest.raises(PaymentExceedsInvoice):
        attempt(30001, [{'invoice': invoice.pk, 'amount_minor': 30001}])
    assert (balance('AR-USD'), balance(casper)) == (30000, 100000)
    # The service's checks aside, the database will not hold an overpaid invoice.
    with pytest.raises(IntegrityError, match='invoice_not_paid_more_than_its_total'):
        with transaction.atomic():
            Invoice.objects.filter(pk=invoice.pk).update(paid_minor=30001)


@pytest.mark.django_db(transaction=True)
def test_two_payments_for_the_whole_of_one_invoice_at_once(acme, sales, casper):
    invoice = issued_invoice(acme, sales, 30000)
    start = threading.Barrier(8, timeout=TIMEOUT)
    outcomes = []

    def pay_it():
        try:
            start.wait()
            pay(invoice, casper, 30000)
            outcomes.append('paid')
        except InvoiceNotOpen:
            outcomes.append('refused')
        finally:
            connection.close()

    threads = [threading.Thread(target=pay_it, daemon=True) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(TIMEOUT)

    assert sorted(outcomes) == ['paid'] + ['refused'] * 7
    assert (balance('AR-USD'), balance(casper)) == (0, 130000)
    assert receivables.tie_out() == []


def test_voiding_a_payment_reopens_what_it_paid(acme, sales, casper):
    invoice = issued_invoice(acme, sales, 30000)
    payment = pay(invoice, casper, 30000)

    voided = receivables.void_payment(payment.pk)

    invoice.refresh_from_db()
    assert voided.voided_at is not None
    assert (invoice.status, invoice.paid_minor) == ('open', 0)
    assert (balance('AR-USD'), balance(casper)) == (30000, 100000)
    assert JournalEntry.objects.get(reverses=payment.entry).memo == 'Void of Payment from Acme'
    assert receivables.tie_out() == []
    with pytest.raises(PaymentAlreadyVoided):
        receivables.void_payment(payment.pk)


def test_voiding_an_invoice_reverses_its_entry_and_keeps_its_number(acme, sales, casper):
    paid, unpaid = issued_invoice(acme, sales, 30000), issued_invoice(acme, sales, 500)
    pay(paid, casper, 100)

    with pytest.raises(InvoiceHasPayments):
        receivables.void_invoice(paid.pk)
    voided = receivables.void_invoice(unpaid.pk)

    assert (voided.status, voided.number) == ('void', 2)
    assert (balance('AR-USD'), balance(sales)) == (29900, 30000)
    assert receivables.tie_out() == []
    with pytest.raises(InvoiceNotOpen):
        receivables.void_invoice(unpaid.pk)
    assert issued_invoice(acme, sales, 1).number == 3


# Aging


def days_ago(days):
    return TODAY - datetime.timedelta(days=days)


def test_aging_puts_each_document_in_the_bucket_of_its_due_date(acme, sales, casper):
    other = Party.objects.create(kind='customer', name='Zenith')
    due = {'not due': -10, 'due today': 0, '1 day': 1, '30 days': 30, '31 days': 31, '75 days': 75, '200 days': 200}
    invoices = {
        label: issued_invoice(acme, sales, 1000, issued_on=days_ago(days + 30), due_on=days_ago(days))
        for label, days in due.items()
    }
    pay(invoices['75 days'], casper, 400)
    pay(invoices['200 days'], casper, 1000)  # paid in full: not in the report
    issued_invoice(other, sales, 250, issued_on=days_ago(40), due_on=days_ago(10))
    receivables.create_invoice(RECEIVABLE, acme.pk, [{'description': 'd', 'account': sales.pk, 'amount_minor': 9}])

    report = receivables.aging(RECEIVABLE)

    assert report['as_of'] == TODAY
    assert report['parties'] == [
        {
            'party': acme.pk,
            'name': 'Acme',
            'currency': 'USD',
            'current': 2000,
            'days_1_30': 2000,
            'days_31_60': 1000,
            'days_61_90': 600,
            'days_over_90': 0,
            'total': 5600,
        },
        {
            'party': other.pk,
            'name': 'Zenith',
            'currency': 'USD',
            'current': 0,
            'days_1_30': 250,
            'days_31_60': 0,
            'days_61_90': 0,
            'days_over_90': 0,
            'total': 250,
        },
    ]
    assert sum(party['total'] for party in report['parties']) == balance('AR-USD')


def test_aging_as_of_an_earlier_date(acme, sales, casper):
    invoice = issued_invoice(acme, sales, 1000, issued_on=days_ago(60), due_on=days_ago(30))
    pay(invoice, casper, 1000, paid_on=days_ago(5))
    issued_invoice(acme, sales, 77, issued_on=days_ago(2), due_on=TODAY)

    # Ten days ago the first was unpaid and 20 days late, and the second did not exist.
    report = receivables.aging(RECEIVABLE, as_of=days_ago(10))

    assert [(party['days_1_30'], party['total']) for party in report['parties']] == [(1000, 1000)]
    assert receivables.aging(PAYABLE)['parties'] == []


def test_aging_runs_one_query(acme, sales, django_assert_num_queries):
    for number in range(15):
        party = Party.objects.create(kind='customer', name=f'Customer {number}')
        issued_invoice(party, sales, 100, issued_on=days_ago(200), due_on=days_ago(number * 9))

    with django_assert_num_queries(1):
        assert len(receivables.aging(RECEIVABLE)['parties']) == 15


# The subledger and the ledger agree


def test_verify_ledger_reports_a_control_account_that_drifted(acme, sales, capsys):
    invoice = issued_invoice(acme, sales, 30000)
    call_command('verify_ledger')
    assert 'The ledger is sound.' in capsys.readouterr().out

    # A document changed without its entry: what the subledger must never do.
    Invoice.objects.filter(pk=invoice.pk).update(total_minor=29000)

    with pytest.raises(CommandError, match='AR-USD: the ledger says 30000, open documents add up to 29000'):
        call_command('verify_ledger')


# The endpoints


def test_from_invoice_to_payment_over_the_api(api_client, bookkeeper, sales, casper):
    party = api_client.post(reverse('party-list'), {'kind': 'customer', 'name': 'Acme'})
    assert party.status_code == 201
    payload = {
        'kind': 'receivable',
        'party': party.data['id'],
        'reference': 'PO-9',
        'lines': [{'description': 'Licences', 'account': sales.pk, 'amount_minor': 30000}],
    }
    draft = api_client.post(reverse('invoice-list'), payload, headers={'Idempotency-Key': 'inv-1'})
    assert (
        api_client.post(reverse('invoice-list'), payload, headers={'Idempotency-Key': 'inv-1'}).json() == draft.json()
    )
    assert (draft.status_code, draft.data['status'], draft.data['total_minor']) == (201, 'draft', 30000)
    url = reverse('invoice-detail', kwargs={'pk': draft.data['id']})

    issued = api_client.post(url + '/issue')
    assert (issued.data['status'], issued.data['number'], issued.data['outstanding_minor']) == ('open', 1, 30000)
    assert api_client.post(url + '/issue').data['code'] == 'invoice_not_draft'
    entry = api_client.get(reverse('entry-detail', kwargs={'pk': issued.data['entry']}))
    assert entry.data['posted_by'] == bookkeeper.pk

    listed = api_client.get(
        reverse('invoice-list'), {'kind': 'receivable', 'status': 'open', 'party': party.data['id']}
    )
    assert [invoice['id'] for invoice in listed.data['results']] == [draft.data['id']]

    payment = api_client.post(
        reverse('payment-list'),
        {
            'kind': 'receivable',
            'party': party.data['id'],
            'bank_account': casper.pk,
            'amount_minor': 10000,
            'applications': [{'invoice': draft.data['id'], 'amount_minor': 10000}],
        },
    )
    assert (payment.status_code, payment.data['applications']) == (
        201,
        [{'invoice': draft.data['id'], 'amount_minor': 10000}],
    )
    assert api_client.get(url).data['outstanding_minor'] == 20000

    aging = api_client.get(reverse('aging'), {'kind': 'receivable'})
    assert [(row['name'], row['current'], row['total']) for row in aging.data['parties']] == [('Acme', 20000, 20000)]

    assert api_client.post(url + '/void').data['code'] == 'invoice_has_payments'
    payment_url = reverse('payment-detail', kwargs={'pk': payment.data['id']})
    assert api_client.post(payment_url + '/void').data['voided_at'] is not None
    assert api_client.post(payment_url + '/void').data['code'] == 'payment_already_voided'
    assert api_client.post(url + '/void').data['status'] == 'void'
    assert api_client.get(reverse('aging')).data['parties'] == []
    assert api_client.get(reverse('payment-list')).data['results'][0]['id'] == payment.data['id']


def test_receivables_endpoint_refusals(api_client, reader_client, acme, sales):
    missing = {
        'kind': 'receivable',
        'party': 2**40,
        'lines': [{'description': 'x', 'account': sales.pk, 'amount_minor': 5}],
    }
    assert api_client.post(reverse('invoice-list'), missing).data['code'] == 'party_not_found'
    wrong = {**missing, 'party': acme.pk, 'kind': 'payable'}
    assert api_client.post(reverse('invoice-list'), wrong).data['code'] == 'invalid_invoice'
    assert api_client.post(reverse('invoice-list'), {**missing, 'lines': []}).status_code == 400
    for name in ('invoice', 'payment', 'party'):
        response = api_client.get(reverse(f'{name}-detail', kwargs={'pk': 2**40}))
        assert (response.status_code, response.data['code']) == (404, f'{name}_not_found')
    assert api_client.get(reverse('aging'), {'kind': 'everything'}).status_code == 400

    assert reader_client.get(reverse('invoice-list')).status_code == 200
    assert reader_client.post(reverse('invoice-list'), missing).status_code == 403
    assert reader_client.post(reverse('party-list'), {'kind': 'customer', 'name': 'x'}).status_code == 403
