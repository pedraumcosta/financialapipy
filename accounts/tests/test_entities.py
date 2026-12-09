"""
Entities: several sets of books in one database, each balanced on its own,
and money moving between them.
"""

import pytest
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from accounts import ledger, periods, receivables
from accounts.ledger import credit, debit
from accounts.models import Account, Entity, JournalEntry, JournalLine, Party, default_entity
from accounts.tests.conftest import client_for, make_user
from accounts.usecases import (
    AccountCodeTaken,
    CurrencyMismatch,
    DifferentEntities,
    EntityNotFound,
    InsufficientFunds,
    NotAnAssetAccount,
    SameEntity,
    UnbalancedEntry,
    create_entity,
    intercompany_transfer,
    open_account,
    transfer,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def parent(db):
    return default_entity()


@pytest.fixture
def subsidiary(parent):
    return create_entity('SUB', 'Subsidiary Ltd', parent=parent.pk)


@pytest.fixture
def sub_bank(subsidiary):
    return open_account('Subsidiary bank', entity=subsidiary.pk, balance_minor=20000)


def balance(account):
    return Account.objects.get(pk=account.pk).balance_minor


def test_an_account_belongs_to_the_main_entity_unless_told_otherwise(casper, subsidiary, sub_bank):
    assert casper.entity == default_entity()
    assert (default_entity().code, sub_bank.entity) == ('MAIN', subsidiary)
    assert subsidiary.parent == default_entity()
    with pytest.raises(EntityNotFound):
        open_account('Nowhere', entity=2**40)


def test_each_entity_has_its_own_system_accounts_and_codes(casper, sub_bank, subsidiary):
    # Opening balances went to an equity account of each entity, with the same code.
    opening = Account.objects.filter(code='OPENING-USD').order_by('entity_id')
    assert [(account.entity_id, ledger.balance_of(account)) for account in opening] == [
        (casper.entity_id, 100000),
        (subsidiary.pk, 20000),
    ]
    open_account('Rent', type='expense', code='6100')
    open_account('Rent', type='expense', code='6100', entity=subsidiary.pk)
    with pytest.raises(AccountCodeTaken, match='SUB already has an account with the code 6100'):
        open_account('Rent again', type='expense', code='6100', entity=subsidiary.pk)
    # Accounts without a code are not compared.
    open_account('No code', entity=subsidiary.pk)
    open_account('No code either', entity=subsidiary.pk)


def test_an_entry_balances_within_each_entity(casper, sub_bank):
    # It balances overall, and moves 500 out of one set of books into another.
    with pytest.raises(UnbalancedEntry, match='within each entity'):
        ledger.post_entry([debit(sub_bank.pk, 500), credit(casper.pk, 500)], memo='Across')

    assert (balance(casper), balance(sub_bank)) == (100000, 20000)


@pytest.mark.django_db(transaction=True)
def test_database_refuses_an_entry_that_balances_only_across_entities(casper, sub_bank):
    with pytest.raises(IntegrityError, match='does not balance'):
        with transaction.atomic():
            entry = JournalEntry.objects.create(entry_date=timezone.localdate(), memo='Written directly')
            JournalLine.objects.create(entry=entry, account=sub_bank, debit_minor=500, currency='USD')
            JournalLine.objects.create(entry=entry, account=casper, credit_minor=500, currency='USD')


def test_an_ordinary_transfer_stays_inside_one_entity(casper, sub_bank):
    with pytest.raises(DifferentEntities):
        transfer(casper.pk, sub_bank.pk, 500)


def test_an_intercompany_transfer_leaves_mirror_balances(casper, sub_bank, parent, subsidiary):
    record = intercompany_transfer(casper.pk, sub_bank.pk, 5000)

    due_from_sub = Account.objects.get(entity=parent, code='IC-SUB-USD')
    due_from_parent = Account.objects.get(entity=subsidiary, code='IC-MAIN-USD')
    assert (due_from_sub.counterparty, due_from_parent.counterparty) == (subsidiary, parent)
    assert set(record.entry.lines.values_list('account_id', 'debit_minor', 'credit_minor')) == {
        (casper.pk, 0, 5000),
        (due_from_sub.pk, 5000, 0),
        (sub_bank.pk, 5000, 0),
        (due_from_parent.pk, 0, 5000),
    }
    assert (balance(casper), balance(sub_bank)) == (95000, 25000)
    # The subsidiary owes the parent 5,000: one account says +5,000, the other -5,000.
    assert (balance(due_from_sub), balance(due_from_parent)) == (5000, -5000)
    assert ledger.accounts_out_of_balance() == []
    assert ledger.trial_balance()['balanced']

    # Money going back the other way reduces both, through the same two accounts.
    intercompany_transfer(sub_bank.pk, casper.pk, 7000)
    assert (balance(due_from_sub), balance(due_from_parent)) == (-2000, 2000)
    assert Account.objects.filter(counterparty__isnull=False).count() == 2


def test_intercompany_transfer_refusals(casper, basil, sub_bank, subsidiary):
    euros = open_account('Subsidiary euros', entity=subsidiary.pk, currency='EUR')
    loan = open_account('Subsidiary loan', entity=subsidiary.pk, type='liability')

    with pytest.raises(SameEntity):
        intercompany_transfer(casper.pk, basil.pk, 100)
    with pytest.raises(CurrencyMismatch):
        intercompany_transfer(casper.pk, euros.pk, 100)
    with pytest.raises(NotAnAssetAccount):
        intercompany_transfer(casper.pk, loan.pk, 100)
    with pytest.raises(InsufficientFunds):
        intercompany_transfer(sub_bank.pk, casper.pk, 20001)
    assert not Account.objects.filter(counterparty__isnull=False, balance_minor__gt=0).exists()


def test_the_trial_balance_is_per_entity(casper, basil, sub_bank, parent, subsidiary):
    intercompany_transfer(casper.pk, sub_bank.pk, 5000)

    whole = ledger.trial_balance()
    one = ledger.trial_balance(entity_id=subsidiary.pk)

    assert whole['balanced'] and one['balanced']
    assert [(total['entity'], total['debit_minor'], total['credit_minor']) for total in whole['totals']] == [
        (parent.pk, 170025, 170025),
        (subsidiary.pk, 25000, 25000),
    ]
    assert {account.entity_id for account in one['accounts']} == {subsidiary.pk}
    assert [total['entity'] for total in one['totals']] == [subsidiary.pk]


def test_a_period_close_sweeps_each_entity_into_its_own_retained_earnings(casper, sub_bank, parent, subsidiary):
    import datetime

    for bank, amount in ((casper, 900), (sub_bank, 400)):
        sales = open_account('Sales', type='revenue', entity=bank.entity_id)
        ledger.post_entry(
            [debit(bank.pk, amount), credit(sales.pk, amount)], memo='Sale', entry_date=datetime.date(2026, 11, 5)
        )
    november = periods.create_period('November', datetime.date(2026, 11, 1), datetime.date(2026, 11, 30))

    periods.close_period(november.pk, transfer_income=True)

    retained = {account.entity_id: account.balance_minor for account in Account.objects.filter(code='RETAINED-USD')}
    assert retained == {parent.pk: 900, subsidiary.pk: 400}
    assert ledger.trial_balance()['balanced']


def test_each_entity_numbers_its_own_invoices_and_has_its_own_control_account(casper, sub_bank, subsidiary):
    customer = Party.objects.create(kind='customer', name='Acme')

    def invoice(entity_id, amount):
        sales = open_account('Sales', type='revenue', entity=entity_id)
        draft = receivables.create_invoice(
            'receivable', customer.pk, [{'description': 'Work', 'account': sales.pk, 'amount_minor': amount}]
        )
        return receivables.issue_invoice(draft.pk)

    first, second = invoice(casper.entity_id, 700), invoice(subsidiary.pk, 300)

    assert (first.entity_id, first.number, second.entity_id, second.number) == (casper.entity_id, 1, subsidiary.pk, 1)
    control = {account.entity_id: account.balance_minor for account in Account.objects.filter(code='AR-USD')}
    assert control == {casper.entity_id: 700, subsidiary.pk: 300}
    assert receivables.tie_out() == []

    # A payment goes through a bank account of the invoice's own entity.
    with pytest.raises(receivables.InvalidPayment, match='different entities'):
        receivables.record_payment(
            'receivable', customer.pk, casper.pk, 300, [{'invoice': second.pk, 'amount_minor': 300}]
        )
    mixed = [
        {
            'description': 'A',
            'account': Account.objects.get(entity=casper.entity_id, name='Sales').pk,
            'amount_minor': 1,
        },
        {'description': 'B', 'account': Account.objects.get(entity=subsidiary, name='Sales').pk, 'amount_minor': 1},
    ]
    with pytest.raises(receivables.InvalidInvoice, match='one entity'):
        receivables.create_invoice('receivable', customer.pk, mixed)


# The endpoints


def test_entity_endpoints_and_accounts_in_an_entity(casper):
    manager = client_for(make_user('controller', 'manage_entities', 'post_entries'))
    parent = default_entity()

    created = manager.post(reverse('entity-list'), {'code': 'SUB', 'name': 'Subsidiary Ltd', 'parent': parent.pk})
    assert (created.status_code, created.data['parent'], created.data['base_currency']) == (201, parent.pk, 'USD')
    assert manager.post(reverse('entity-list'), {'code': 'SUB', 'name': 'Again'}).status_code == 400
    assert (
        manager.post(reverse('entity-list'), {'code': 'X', 'name': 'x', 'parent': 2**40}).data['code']
        == 'entity_not_found'
    )
    assert [entity['code'] for entity in manager.get(reverse('entity-list')).data['results']] == ['MAIN', 'SUB']
    assert manager.get(reverse('entity-detail', kwargs={'pk': 2**40})).data['code'] == 'entity_not_found'

    bank = manager.post(
        reverse('account-list'), {'name': 'Sub bank', 'entity': created.data['id'], 'balance_minor': 900}
    )
    assert (bank.status_code, bank.data['entity'], bank.data['counterparty']) == (201, created.data['id'], None)
    assert manager.post(reverse('account-list'), {'name': 'x', 'entity': 2**40}).data['code'] == 'entity_not_found'

    payload = {'from_account': casper.pk, 'to_account': bank.data['id'], 'amount_minor': 100}
    refused = manager.post(reverse('transfer-list'), payload)
    assert (refused.status_code, refused.data['code']) == (422, 'different_entities')
    moved = manager.post(reverse('transfer-intercompany'), payload, headers={'Idempotency-Key': 'ic-1'})
    again = manager.post(reverse('transfer-intercompany'), payload, headers={'Idempotency-Key': 'ic-1'})
    assert (moved.status_code, again.json()) == (201, moved.json())
    assert (balance(casper), Account.objects.get(pk=bank.data['id']).balance_minor) == (99900, 1000)

    report = manager.get(reverse('trial-balance'), {'entity': created.data['id']})
    assert report.data['balanced'] is True
    assert {row['entity'] for row in report.data['accounts']} == {created.data['id']}
    # Renaming an account does not move it.
    renamed = manager.put(
        reverse('account-detail', kwargs={'pk': bank.data['id']}), {'name': 'Renamed', 'entity': parent.pk}
    )
    assert renamed.data['entity'] == created.data['id']


def test_managing_entities_is_its_own_permission(api_client, casper):
    assert api_client.get(reverse('entity-list')).status_code == 200
    assert api_client.post(reverse('entity-list'), {'code': 'X', 'name': 'x'}).status_code == 403
    assert api_client.post(reverse('transfer-intercompany'), {}).status_code == 403
    assert Entity.objects.count() == 1
