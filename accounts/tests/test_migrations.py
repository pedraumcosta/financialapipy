import importlib

import pytest
from django.db import IntegrityError, connection
from django.db.migrations.executor import MigrationExecutor

backfill = importlib.import_module('accounts.migrations.0005_backfill_balance_minor')

LEGACY = '0002_account_balance'  # the schema at tag v2021-prototype
BACKFILL = '0005_backfill_balance_minor'
CONTRACT = '0006_drop_float_balance_add_check'


@pytest.mark.parametrize('balance, balance_minor', [
    (650.25, 65025),
    (1000.0, 100000),
    (0.0, 0),
    (0.29, 29),  # int(0.29 * 100) is 28
    (0.1 + 0.2, 30),  # 0.30000000000000004
    (0.19999999999999998, 20),  # what the 2021 code stored for 0.30 - 0.10
    (0.125, 12),  # a tie goes to the even neighbour...
    (0.135, 14),  # ...in both directions
])
def test_to_minor_units(balance, balance_minor):
    assert backfill.to_minor_units(balance) == balance_minor


@pytest.mark.parametrize('balance', [650.25, 1000.0, 0.0, 0.29, 0.01])
def test_conversion_round_trips(balance):
    assert backfill.to_major_units(backfill.to_minor_units(balance)) == balance


@pytest.fixture
def migrate_accounts():
    """Migrate the accounts app to a named migration and return its Account
    model as it was at that point. The latest schema is restored afterwards."""

    def migrate(name):
        target = [('accounts', name)]
        MigrationExecutor(connection).migrate(target)
        state = MigrationExecutor(connection).loader.project_state(target)
        return state.apps.get_model('accounts', 'Account')

    yield migrate

    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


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
