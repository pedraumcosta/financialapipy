"""
What keeps the ledger's rules standing when something goes around the
application: a database role that cannot, balances that need no lock,
overdraft limits, and the checks on migrations.
"""

import threading

import psycopg
import pytest
from django.conf import settings
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.urls import reverse

from accounts import ledger
from accounts.ledger import credit, debit
from accounts.models import Account
from accounts.usecases import (
    InsufficientFunds,
    InvalidAccount,
    OverdraftInUse,
    open_account,
    transfer,
    update_account,
)

pytestmark = pytest.mark.django_db

TIMEOUT = 10


def balance(account):
    return Account.objects.get(pk=account.pk).balance_minor


# An account that keeps no balance on its row


@pytest.mark.django_db(transaction=True)
def test_opening_two_accounts_at_once_does_not_make_one_wait(casper):
    """
    Both openings credit the same equity account. With its balance on its
    row the second waited for the first to commit; now neither locks it.
    """
    posted = threading.Event()
    commit = threading.Event()

    def open_and_hold_the_commit():
        try:
            with transaction.atomic():
                open_account('First', balance_minor=500)
                posted.set()
                commit.wait(TIMEOUT)
        finally:
            connection.close()

    holder = threading.Thread(target=open_and_hold_the_commit, daemon=True)
    holder.start()
    assert posted.wait(TIMEOUT)
    try:
        # A statement that had to wait would be cancelled after 300 ms.
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '300ms'")
        second = open_account('Second', balance_minor=700)
    finally:
        commit.set()
        holder.join(TIMEOUT)
        with connection.cursor() as cursor:
            cursor.execute('RESET lock_timeout')

    assert second.balance_minor == 700
    equity = Account.objects.get(code='OPENING-USD')
    assert (equity.balance_derived, equity.balance_minor, ledger.balance_of(equity)) == (True, 0, 100000 + 500 + 700)
    assert ledger.accounts_out_of_balance() == []


def test_an_account_without_a_balance_on_its_row_is_posted_to_and_read(casper):
    sales = open_account('Sales', type='revenue', balance_derived=True)

    ledger.post_entry([debit(casper.pk, 900), credit(sales.pk, 900)], memo='Sale')
    ledger.post_entry([debit(sales.pk, 1000), credit(casper.pk, 1000)], memo='Refund')

    # Nothing on the row, and nothing to stop it going below zero.
    assert (balance(sales), ledger.balance_of(sales)) == (0, -100)
    assert ledger.balances_of(Account.objects.filter(pk__in=[casper.pk, sales.pk])) == {
        casper.pk: 99900,
        sales.pk: -100,
    }
    assert ledger.accounts_out_of_balance() == []
    assert ledger.trial_balance()['balanced']


def test_assets_and_liabilities_keep_their_balance_on_the_row():
    for account_type in ('asset', 'liability'):
        with pytest.raises(InvalidAccount, match='refuse an overdraft'):
            open_account('No', type=account_type, balance_derived=True)


def test_the_account_list_shows_derived_balances_in_one_extra_query(api_client, casper, django_assert_num_queries):
    for number in range(5):
        account = open_account(f'Income {number}', type='revenue', balance_derived=True)
        ledger.post_entry([debit(casper.pk, 10 + number), credit(account.pk, 10 + number)], memo='Sale')

    # The page of accounts, then the balances of those that keep none.
    with django_assert_num_queries(2):
        response = api_client.get(reverse('account-list'))

    shown = {row['name']: row['balance_minor'] for row in response.data['results']}
    assert [shown[f'Income {number}'] for number in range(5)] == [10, 11, 12, 13, 14]
    assert shown['Opening balances (USD)'] == 100000
    created = api_client.post(reverse('account-list'), {'name': 'Fees', 'type': 'expense', 'balance_derived': True})
    assert (created.status_code, created.data['balance_derived'], created.data['balance_minor']) == (201, True, 0)
    refused = api_client.post(reverse('account-list'), {'name': 'Bank', 'balance_derived': True})
    assert (refused.status_code, refused.data['code']) == (422, 'invalid_account')


# Overdraft limits


def test_an_account_may_go_below_zero_as_far_as_its_limit(casper, basil):
    overdraft = open_account('Overdraft account', balance_minor=1000, overdraft_limit_minor=5000)

    transfer(overdraft.pk, basil.pk, 6000)
    assert balance(overdraft) == -5000
    with pytest.raises(InsufficientFunds):
        transfer(overdraft.pk, basil.pk, 1)
    # The service's check aside, the database holds the limit.
    with pytest.raises(IntegrityError, match='account_balance_within_overdraft_limit'):
        with transaction.atomic():
            Account.objects.filter(pk=overdraft.pk).update(balance_minor=-5001)
    assert ledger.accounts_out_of_balance() == []


def test_the_limit_cannot_be_lowered_below_what_is_in_use(casper, basil):
    overdraft = open_account('Overdraft account', overdraft_limit_minor=5000)
    transfer(overdraft.pk, basil.pk, 3000)

    with pytest.raises(OverdraftInUse, match='overdrawn by 3000'):
        update_account(overdraft.pk, overdraft_limit_minor=2999)
    assert update_account(overdraft.pk, overdraft_limit_minor=3000).overdraft_limit_minor == 3000
    with pytest.raises(IntegrityError, match='account_overdraft_limit_not_negative'):
        with transaction.atomic():
            Account.objects.filter(pk=casper.pk).update(overdraft_limit_minor=-1)


def test_overdraft_limit_over_the_api(api_client, basil):
    created = api_client.post(reverse('account-list'), {'name': 'Overdraft account', 'overdraft_limit_minor': 5000})
    assert (created.status_code, created.data['overdraft_limit_minor']) == (201, 5000)
    url = reverse('account-detail', kwargs={'pk': created.data['id']})
    payload = {'from_account': created.data['id'], 'to_account': basil.pk, 'amount_minor': 4000}
    assert api_client.post(reverse('transfer-list'), payload).status_code == 201

    lowered = api_client.put(url, {'name': 'Overdraft account', 'overdraft_limit_minor': 100})
    assert (lowered.status_code, lowered.data['code']) == (409, 'overdraft_in_use')
    raised = api_client.put(url, {'name': 'Renamed', 'overdraft_limit_minor': 9000})
    assert (raised.data['name'], raised.data['overdraft_limit_minor'], raised.data['balance_minor']) == (
        'Renamed',
        9000,
        -4000,
    )
    assert api_client.put(url, {'name': 'x', 'overdraft_limit_minor': -1}).status_code == 400
    assert api_client.post(reverse('account-list'), {'name': 'x', 'overdraft_limit_minor': -1}).status_code == 400


# The application's database role


@pytest.fixture
def as_application_role(casper, basil, monkeypatch):
    """A connection to the test database as a role set up by `setup_app_role`."""
    transfer(casper.pk, basil.pk, 100)
    monkeypatch.setenv('APP_ROLE_PASSWORD', 'only-for-this-test')
    call_command('setup_app_role', 'ledger_app_test', create_with_password_from='APP_ROLE_PASSWORD', verbosity=0)
    database = settings.DATABASES['default']
    link = psycopg.connect(
        dbname=connection.settings_dict['NAME'],
        user='ledger_app_test',
        password='only-for-this-test',
        host=database['HOST'],
        port=database['PORT'],
        autocommit=True,
    )
    yield link
    link.close()
    with connection.cursor() as cursor:
        cursor.execute('DROP OWNED BY ledger_app_test')
        cursor.execute('DROP ROLE ledger_app_test')


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    'statement',
    [
        'TRUNCATE journal_line',
        'TRUNCATE journal_entry CASCADE',
        'UPDATE journal_line SET debit_minor = 1',
        'DELETE FROM journal_entry',
        'DROP TRIGGER journal_line_append_only ON journal_line',
        'ALTER TABLE journal_line DISABLE TRIGGER journal_line_append_only',
        'ALTER TABLE journal_line DISABLE TRIGGER ALL',
        'DROP FUNCTION journal_is_append_only() CASCADE',
        'ALTER TABLE accounts_account DROP CONSTRAINT account_balance_within_overdraft_limit',
        'DROP TABLE journal_line',
        'CREATE TABLE elsewhere (id int)',
    ],
)
def test_the_application_role_cannot_go_around_the_journal(as_application_role, statement):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        as_application_role.execute(statement)


@pytest.mark.django_db(transaction=True)
def test_the_application_role_can_do_its_work(as_application_role, casper):
    link = as_application_role

    assert link.execute('SELECT count(*) FROM journal_line').fetchone()[0] >= 2
    link.execute('UPDATE accounts_account SET name = %s WHERE id = %s', ['Renamed', casper.pk])
    # It can post: an entry and its lines in one transaction, checked by the same triggers.
    with link.transaction():
        entry_id = link.execute(
            "INSERT INTO journal_entry (entry_date, posted_at, memo) VALUES (current_date, now(), 'As the app')"
            ' RETURNING id'
        ).fetchone()[0]
        link.execute(
            'INSERT INTO journal_line (entry_id, account_id, debit_minor, credit_minor, currency)'
            " SELECT %s, id, 5, 0, 'USD' FROM accounts_account WHERE id = %s",
            [entry_id, casper.pk],
        )
        link.execute(
            'INSERT INTO journal_line (entry_id, account_id, debit_minor, credit_minor, currency)'
            " SELECT %s, id, 0, 5, 'USD' FROM accounts_account WHERE code = 'OPENING-USD'",
            [entry_id],
        )
    # And the triggers still apply to it: an unbalanced entry does not commit.
    with pytest.raises(psycopg.errors.CheckViolation, match='fewer than two lines'):
        with link.transaction():
            link.execute(
                "INSERT INTO journal_entry (entry_date, posted_at, memo) VALUES (current_date, now(), 'Empty')"
            )


# Migrations that would block a table in use


def test_no_migration_after_the_baseline_blocks_an_existing_table(capsys):
    call_command('check_migrations')
    assert 'No migration after the baseline' in capsys.readouterr().out


def test_the_migration_check_recognises_what_blocks():
    from django.contrib.postgres.operations import AddIndexConcurrently
    from django.db import migrations, models

    from accounts.management.commands.check_migrations import problems_in
    from accounts.migration_operations import AddConstraintNotValid

    check = models.CheckConstraint(condition=models.Q(amount__gt=0), name='positive')
    index = models.Index(fields=['amount'], name='by_amount')

    def migration(*operations, atomic=True):
        made = migrations.Migration('0099_example', 'accounts')
        made.operations, made.atomic = list(operations), atomic
        return made

    blocking = migration(migrations.AddConstraint('account', check), migrations.AddIndex('account', index))
    assert [problem.split(':')[0] for problem in problems_in(blocking)] == [
        'AddConstraint positive on account',
        'AddIndex by_amount on account',
    ]
    # On a table the same migration creates there is nothing to block.
    new_table = migration(
        migrations.CreateModel('Thing', [('id', models.BigAutoField(primary_key=True))]),
        migrations.AddConstraint('thing', check),
        migrations.AddIndex('thing', index),
    )
    assert problems_in(new_table) == []
    safe = migration(AddConstraintNotValid('account', check), AddIndexConcurrently('account', index), atomic=False)
    assert problems_in(safe) == []
    # The safe operations in one transaction keep the lock they were meant to avoid.
    assert 'atomic = False' in problems_in(migration(AddConstraintNotValid('account', check)))[0]


@pytest.mark.django_db(transaction=True)
def test_every_check_constraint_is_validated_after_migrating():
    with connection.cursor() as cursor:
        cursor.execute("SELECT conname FROM pg_constraint WHERE contype = 'c' AND NOT convalidated")
        assert cursor.fetchall() == []
        cursor.execute('SELECT indexrelid::regclass FROM pg_index WHERE NOT indisvalid')
        assert cursor.fetchall() == []


# Search beyond the memo


def test_search_by_account_name_and_by_bank_description(api_client, casper, basil):
    import datetime

    from accounts import bank
    from accounts.models import BankTransaction

    rent = open_account('Office rent', type='expense', code='6100')
    paid = ledger.post_entry([debit(rent.pk, 900), credit(casper.pk, 900)], memo='December')
    other = transfer(casper.pk, basil.pk, 900).entry
    line = BankTransaction.objects.create(
        bank_account=casper,
        external_id='b-1',
        posted_on=datetime.date.today(),
        amount_minor=-900,
        description='SEPA HARBOUR PROPERTIES',
    )
    bank.manual_match(casper.pk, [line.pk], [paid.pk], None)

    def found(**filters):
        response = api_client.get(reverse('entry-list'), filters)
        assert response.status_code == 200, response.data
        return {entry['id'] for entry in response.data['results']}

    assert found(account_name='rent') == {paid.pk}
    assert found(account_name='61') == {paid.pk}
    assert found(bank_description='harbour') == {paid.pk}
    assert found(bank_description='nothing') == set()
    # The account named and the amount are about the same line.
    assert found(account_name='rent', amount_min=900) == {paid.pk}
    assert found(account_name='basil', amount_min=900, amount_max=900) == {other.pk}
    assert found(account_name='rent', q='december', bank_description='sepa') == {paid.pk}
    assert api_client.get(reverse('entry-list'), {'account_name': 'r'}).status_code == 400
