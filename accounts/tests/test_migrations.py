import datetime
import importlib

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from accounts.models import default_entity

backfill = importlib.import_module('accounts.migrations.0005_backfill_balance_minor')

LEGACY = '0002_account_balance'  # the schema at tag v2021-prototype
BACKFILL = '0005_backfill_balance_minor'
CONTRACT = '0006_drop_float_balance_add_check'
BEFORE_LEDGER = '0007_transfer'
OPENING_BALANCES = '0009_opening_balances'


@pytest.mark.parametrize(
    'balance, balance_minor',
    [
        (650.25, 65025),
        (1000.0, 100000),
        (0.0, 0),
        (0.29, 29),  # int(0.29 * 100) is 28
        (0.1 + 0.2, 30),  # 0.30000000000000004
        (0.19999999999999998, 20),  # what the 2021 code stored for 0.30 - 0.10
        (0.125, 12),  # a tie goes to the even neighbour...
        (0.135, 14),  # ...in both directions
    ],
)
def test_to_minor_units(balance, balance_minor):
    assert backfill.to_minor_units(balance) == balance_minor


@pytest.mark.parametrize('balance', [650.25, 1000.0, 0.0, 0.29, 0.01])
def test_conversion_round_trips(balance):
    assert backfill.to_major_units(backfill.to_minor_units(balance)) == balance


@pytest.fixture
def migrate_accounts():
    """Migrate the accounts app to a named migration and return its Account
    model as it was at that point. The latest schema is restored afterwards."""

    def migrate(name, model='Account'):
        target = [('accounts', name)]
        MigrationExecutor(connection).migrate(target)
        state = MigrationExecutor(connection).loader.project_state(target)
        return state.apps.get_model('accounts', model)

    def to_latest():
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    migrate.to_latest = to_latest
    yield migrate
    to_latest()


@pytest.mark.django_db(transaction=True)
def test_backfill_converts_the_2021_float_balances(migrate_accounts):
    Account = migrate_accounts(LEGACY)
    basil = Account.objects.create(name='Basil', balance=650.25)
    drifted = Account.objects.create(name='Drifted', balance=0.1 + 0.2)

    Account = migrate_accounts(BACKFILL)

    basil = Account.objects.get(pk=basil.pk)
    assert basil.balance_minor == 65025
    assert basil.currency == 'USD'
    assert Account.objects.get(pk=drifted.pk).balance_minor == 30


@pytest.mark.django_db(transaction=True)
def test_backfill_is_reversible(migrate_accounts):
    Account = migrate_accounts(BACKFILL)
    basil = Account.objects.create(name='Basil', balance_minor=65025)

    Account = migrate_accounts(LEGACY)

    assert Account.objects.get(pk=basil.pk).balance == 650.25


@pytest.mark.django_db(transaction=True)
def test_contract_stops_on_a_negative_2021_balance(migrate_accounts):
    Account = migrate_accounts(LEGACY)
    Account.objects.create(name='Overdrawn', balance=-5.0)

    with pytest.raises(IntegrityError, match='account_balance_minor_non_negative'):
        migrate_accounts(CONTRACT)

    # The contract step rolled back as a whole; the float is still there.
    Account = migrate_accounts(BACKFILL)
    overdrawn = Account.objects.get()
    assert (overdrawn.balance, overdrawn.balance_minor) == (-5.0, -500)
    overdrawn.delete()


# The ledger: balances become opening entries


@pytest.mark.django_db(transaction=True)
def test_opening_balance_migration_preserves_every_balance(migrate_accounts):
    Account = migrate_accounts(BEFORE_LEDGER)
    held = {
        Account.objects.create(name='Casper', balance_minor=100000).pk: 100000,
        Account.objects.create(name='Basil', balance_minor=65025).pk: 65025,
        Account.objects.create(name='Euros', balance_minor=5000, currency='EUR').pk: 5000,
        Account.objects.create(name='Empty').pk: 0,
    }

    migrate_accounts(OPENING_BALANCES)
    # Checked with the current code, which is what will read these rows, so
    # on the current schema.
    migrate_accounts.to_latest()
    from accounts import ledger
    from accounts.models import Account, JournalEntry

    assert {pk: Account.objects.get(pk=pk).balance_minor for pk in held} == held
    assert ledger.accounts_out_of_balance() == []
    assert ledger.trial_balance()['totals'] == [
        {'entity': default_entity().pk, 'currency': 'EUR', 'debit_minor': 5000, 'credit_minor': 5000},
        {'entity': default_entity().pk, 'currency': 'USD', 'debit_minor': 165025, 'credit_minor': 165025},
    ]
    # One entry per account that held money; the empty account has no history.
    assert JournalEntry.objects.count() == 3
    assert set(JournalEntry.objects.values_list('memo', flat=True)) == {'Opening balance'}
    equity = Account.objects.filter(type='equity').order_by('code')
    assert [(account.code, ledger.balance_of(account)) for account in equity] == [
        ('OPENING-EUR', 5000),
        ('OPENING-USD', 165025),
    ]
    # Neither keeps the number on its row any more.
    assert set(equity.values_list('balance_derived', 'balance_minor')) == {(True, 0)}


@pytest.mark.django_db(transaction=True)
def test_opening_balance_migration_is_reversible(migrate_accounts):
    Account = migrate_accounts(BEFORE_LEDGER)
    casper = Account.objects.create(name='Casper', balance_minor=100000)
    migrate_accounts('0010_journal_triggers')

    Account = migrate_accounts(BEFORE_LEDGER)

    assert list(Account.objects.values_list('pk', 'balance_minor')) == [(casper.pk, 100000)]


# Reconciliation: the matched_entry column becomes match rows


@pytest.mark.django_db(transaction=True)
def test_matched_entries_become_confirmed_matches_and_back(migrate_accounts):
    before = '0017_approvals_and_account_access'
    migrate_accounts(before)
    state = MigrationExecutor(connection).loader.project_state([('accounts', before)]).apps
    Account, JournalEntry, JournalLine, BankTransaction = (
        state.get_model('accounts', name) for name in ('Account', 'JournalEntry', 'JournalLine', 'BankTransaction')
    )
    today = datetime.date(2026, 12, 9)
    with transaction.atomic():
        cash = Account.objects.create(name='Cash', balance_minor=500)
        sales = Account.objects.create(name='Sales', type='revenue', balance_minor=500)
        entry = JournalEntry.objects.create(entry_date=today, memo='Sale')
        JournalLine.objects.create(entry=entry, account=cash, debit_minor=500, currency='USD')
        JournalLine.objects.create(entry=entry, account=sales, credit_minor=500, currency='USD')
        matched = BankTransaction.objects.create(
            bank_account=cash, external_id='a', posted_on=today, amount_minor=500, matched_entry=entry
        )
        unmatched = BankTransaction.objects.create(bank_account=cash, external_id='b', posted_on=today, amount_minor=7)

    migrate_accounts.to_latest()
    from accounts import bank
    from accounts.models import BankMatch

    match = BankMatch.objects.get()
    assert (match.status, match.rule, match.bank_account_id) == ('confirmed', 'exact', cash.pk)
    assert match.signature == bank.signature([matched.pk], [entry.pk])
    assert set(match.items.values_list('bank_transaction_id', 'entry_id', 'active')) == {
        (matched.pk, None, True),
        (None, entry.pk, True),
    }
    assert [line.pk for line in bank.unmatched_lines(cash.pk)] == [unmatched.pk]

    BankTransaction = migrate_accounts(before, model='BankTransaction')
    assert dict(BankTransaction.objects.values_list('external_id', 'matched_entry_id')) == {'a': entry.pk, 'b': None}


# Entities: existing accounts and documents join the main entity


@pytest.mark.django_db(transaction=True)
def test_existing_accounts_join_the_main_entity(migrate_accounts):
    Account = migrate_accounts('0021_receivables_and_payables')
    cash = Account.objects.create(name='Cash', code='1000', balance_minor=500)

    migrate_accounts.to_latest()
    from accounts.models import Account, Entity

    entity = Entity.objects.get()
    assert (entity.code, Account.objects.get(pk=cash.pk).entity_id) == ('MAIN', entity.pk)

    Account = migrate_accounts('0021_receivables_and_payables')
    assert Account.objects.get(pk=cash.pk).code == '1000'
