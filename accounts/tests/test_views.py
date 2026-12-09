import datetime

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from accounts import ledger
from accounts.api_errors import ERROR_STATUS
from accounts.models import Account, JournalEntry, Transfer, default_entity
from accounts.serializers import (
    AccountSerializer,
    TransferSerializer,
)
from accounts.usecases import DomainError, open_account, transfer, update_account

pytestmark = pytest.mark.django_db

UNKNOWN = 2**40  # an id no account has


def account_url(pk):
    return reverse('account-detail', kwargs={'pk': pk})


# GET all accounts


def test_get_all_accounts(api_client, casper, basil):
    Account.objects.create(name='Watson', balance_minor=70000)
    Account.objects.create(name='James', balance_minor=25000)

    response = api_client.get(reverse('account-list'))

    serializer = AccountSerializer(Account.objects.order_by('pk'), many=True)
    assert response.status_code == status.HTTP_200_OK
    assert response.data['results'] == serializer.data
    # The opening balances made the equity account, after Casper.
    assert [account['name'] for account in response.data['results']] == [
        'Casper',
        'Opening balances (USD)',
        'Basil',
        'Watson',
        'James',
    ]


# GET a single account


def test_get_valid_single_account(api_client, casper, basil):
    response = api_client.get(account_url(casper.pk))

    assert response.status_code == status.HTTP_200_OK
    assert response.data == AccountSerializer(casper).data


def test_get_invalid_single_account(api_client, casper):
    response = api_client.get(account_url(UNKNOWN))

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.data['code'] == 'account_not_found'


# POST a new account


def test_create_valid_account(api_client):
    response = api_client.post(reverse('account-list'), {'name': 'Baptist', 'balance_minor': 40000})

    assert response.status_code == status.HTTP_201_CREATED
    account = Account.objects.get(name='Baptist')
    assert response.data['id'] == account.pk
    assert (account.name, account.balance_minor, account.currency) == ('Baptist', 40000, 'USD')
    assert (account.type, account.code) == ('asset', None)


def test_an_opening_balance_is_a_journal_entry(api_client):
    response = api_client.post(reverse('account-list'), {'name': 'Baptist', 'balance_minor': 40000})

    entry = JournalEntry.objects.get()
    equity = Account.objects.get(code='OPENING-USD')
    lines = entry.lines.order_by('pk').values_list('account_id', 'debit_minor', 'credit_minor')
    assert entry.memo == 'Opening balance'
    assert list(lines) == [(response.data['id'], 40000, 0), (equity.pk, 0, 40000)]
    # The equity account keeps no balance on its row; it is the sum of its lines.
    assert (equity.type, equity.balance_derived, equity.balance_minor) == ('equity', True, 0)
    assert ledger.balance_of(equity) == 40000


def test_create_account_with_a_code_and_a_type(api_client):
    payload = {'name': 'Loan', 'code': '2100', 'type': 'liability'}

    response = api_client.post(reverse('account-list'), payload)

    assert response.status_code == status.HTTP_201_CREATED
    assert (response.data['code'], response.data['type']) == ('2100', 'liability')

    # A code is unique within an entity.
    response = api_client.post(reverse('account-list'), payload)
    assert (response.status_code, response.data['code']) == (status.HTTP_409_CONFLICT, 'account_code_taken')
    assert Account.objects.filter(code='2100').count() == 1


def test_create_account_without_a_balance_starts_at_zero(api_client):
    response = api_client.post(reverse('account-list'), {'name': 'Baptist', 'currency': 'EUR'})

    assert response.status_code == status.HTTP_201_CREATED
    assert response.data['balance_minor'] == 0
    assert response.data['currency'] == 'EUR'


@pytest.mark.parametrize(
    'payload',
    [
        {'name': '', 'balance_minor': 60000},
        {'balance_minor': 60000},
        {'name': 'John', 'balance_minor': -60000},
        {'name': 'John', 'balance_minor': 600.5},
        {'name': 'John', 'balance_minor': 'plenty'},
        {'name': 'John', 'currency': 'usd'},
        {'name': 'John', 'currency': 'EURO'},
        {'name': 'John', 'type': 'savings'},
    ],
)
def test_create_invalid_account(api_client, payload):
    response = api_client.post(reverse('account-list'), payload)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not Account.objects.exists()


# PUT an existing account


def test_valid_update_account(api_client, casper):
    response = api_client.put(account_url(casper.pk), {'name': 'Casper II'})

    assert response.status_code == status.HTTP_200_OK
    assert response.data['name'] == 'Casper II'
    assert Account.objects.get(pk=casper.pk).name == 'Casper II'


def test_update_cannot_change_the_balance_or_the_currency(api_client, casper):
    response = api_client.put(
        account_url(casper.pk),
        {'name': 'Casper II', 'balance_minor': 99999999, 'currency': 'EUR', 'type': 'equity', 'code': 'X'},
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.data['balance_minor'] == 100000
    assert response.data['currency'] == 'USD'
    casper.refresh_from_db()
    assert (casper.name, casper.balance_minor, casper.currency) == ('Casper II', 100000, 'USD')
    assert (casper.type, casper.code) == ('asset', None)


def test_update_writes_only_what_it_was_asked_to_change(casper, django_assert_num_queries):
    # A full save would write back the balance as this request read it,
    # undoing any entry posted since. The UPDATE names its columns.
    with CaptureQueriesContext(connection) as queries:
        update_account(casper.pk, name='Casper II')

    updates = [query['sql'] for query in queries if query['sql'].startswith('UPDATE')]
    assert len(updates) == 1
    assert '"name"' in updates[0] and '"balance_minor"' not in updates[0]
    # And it reads the row under a lock, not from an earlier read.
    assert any('FOR UPDATE' in query['sql'] for query in queries)
    casper.refresh_from_db()
    assert (casper.name, casper.balance_minor) == ('Casper II', 100000)


def test_invalid_update_account(api_client, casper):
    response = api_client.put(account_url(casper.pk), {'name': ''})

    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_update_unknown_account(api_client, casper):
    response = api_client.put(account_url(UNKNOWN), {'name': 'Nobody'})

    assert response.status_code == status.HTTP_404_NOT_FOUND


# DELETE an existing account


def test_valid_delete_account(api_client):
    empty = Account.objects.create(name='Empty')

    response = api_client.delete(account_url(empty.pk))

    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert not Account.objects.filter(pk=empty.pk).exists()


def test_delete_is_refused_while_the_account_holds_money(api_client, casper):
    response = api_client.delete(account_url(casper.pk))

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.data['code'] == 'account_not_empty'
    assert Account.objects.filter(pk=casper.pk).exists()


def test_delete_is_refused_for_an_account_that_appears_in_the_journal(api_client, casper, basil):
    transfer(casper.pk, basil.pk, 100000)

    response = api_client.delete(account_url(casper.pk))

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.data['code'] == 'account_has_history'
    assert Account.objects.filter(pk=casper.pk).exists()


def test_invalid_delete_account(api_client, casper):
    response = api_client.delete(account_url(UNKNOWN))

    assert response.status_code == status.HTTP_404_NOT_FOUND


# POST a transfer


def post_transfer(api_client, from_account, to_account, amount_minor):
    return api_client.post(
        reverse('transfer-list'),
        {
            'from_account': from_account,
            'to_account': to_account,
            'amount_minor': amount_minor,
        },
    )


def balance_of(account):
    return Account.objects.get(pk=account.pk).balance_minor


def test_transfer(api_client, casper, basil):
    response = post_transfer(api_client, casper.pk, basil.pk, 10000)

    assert response.status_code == status.HTTP_201_CREATED
    record = Transfer.objects.get()
    assert response.data == TransferSerializer(record).data
    assert response.data['from_account'] == casper.pk
    assert response.data['to_account'] == basil.pk
    assert response.data['amount_minor'] == 10000
    assert response.data['currency'] == 'USD'
    assert response.data['entry'] == record.entry_id

    response = api_client.get(account_url(casper.pk))
    assert response.data['balance_minor'] == 90000

    response = api_client.get(account_url(basil.pk))
    assert response.data['balance_minor'] == 75025


def test_transfer_of_the_exact_balance(api_client, casper, basil):
    response = post_transfer(api_client, casper.pk, basil.pk, 100000)

    assert response.status_code == status.HTTP_201_CREATED
    assert balance_of(casper) == 0
    assert balance_of(basil) == 165025


def test_transfer_with_insufficient_funds(api_client, casper, basil):
    response = post_transfer(api_client, casper.pk, basil.pk, 100001)

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.data['code'] == 'insufficient_funds'
    assert balance_of(casper) == 100000
    assert balance_of(basil) == 65025
    assert not Transfer.objects.exists()


def test_transfer_to_the_same_account(api_client, casper):
    response = post_transfer(api_client, casper.pk, casper.pk, 10000)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.data['code'] == 'same_account'
    assert balance_of(casper) == 100000


def test_transfer_with_an_unknown_account(api_client, casper):
    response = post_transfer(api_client, casper.pk, UNKNOWN, 10000)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.data['code'] == 'account_not_found'
    assert balance_of(casper) == 100000


def test_transfer_between_currencies(api_client, casper):
    euros = Account.objects.create(name='Euros', currency='EUR')

    response = post_transfer(api_client, casper.pk, euros.pk, 10000)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.data['code'] == 'currency_mismatch'
    assert balance_of(casper) == 100000


@pytest.mark.parametrize('amount_minor', [0, -10000])
def test_transfer_of_an_amount_that_is_not_positive(api_client, casper, basil, amount_minor):
    response = post_transfer(api_client, casper.pk, basil.pk, amount_minor)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.data['code'] == 'invalid_amount'
    assert balance_of(casper) == 100000


@pytest.mark.parametrize(
    'payload',
    [
        {},
        {'from_account': 1, 'to_account': 2},
        {'from_account': 1, 'to_account': 2, 'amount_minor': 100.5},
        {'from_account': 1, 'to_account': 2, 'amount_minor': 'plenty'},
        {'from_account': 'casper', 'to_account': 2, 'amount_minor': 100},
    ],
)
def test_transfer_with_a_malformed_body(api_client, payload):
    response = api_client.post(reverse('transfer-list'), payload)

    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_a_get_never_moves_money(api_client, casper, basil):
    # GET on the collection lists transfers.
    response = api_client.get(reverse('transfer-list'))
    assert response.status_code == status.HTTP_200_OK
    assert response.data['results'] == []

    # The 2021 route, which moved money on a GET.
    response = api_client.get(f'/api/v1/transfer/{casper.pk}/{basil.pk}/10000')
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert balance_of(casper) == 100000


def test_transfer_between_accounts_that_are_not_assets(api_client, casper):
    loan = Account.objects.create(name='Loan', type='liability')

    response = post_transfer(api_client, casper.pk, loan.pk, 10000)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.data['code'] == 'not_an_asset_account'
    assert balance_of(casper) == 100000


# GET the trial balance


def test_trial_balance(api_client, casper, basil):
    transfer(casper.pk, basil.pk, 10000)
    equity = Account.objects.get(code='OPENING-USD')

    response = api_client.get(reverse('trial-balance'))

    assert response.status_code == status.HTTP_200_OK
    assert response.data['balanced'] is True
    assert response.data['as_of'] is None
    assert response.data['totals'] == [
        {'entity': default_entity().pk, 'currency': 'USD', 'debit_minor': 175025, 'credit_minor': 175025},
    ]
    rows = {row['id']: (row['debit_minor'], row['credit_minor']) for row in response.data['accounts']}
    assert rows == {
        casper.pk: (100000, 10000),
        basil.pk: (75025, 0),
        equity.pk: (0, 165025),
    }


def test_trial_balance_as_of_a_date_leaves_out_later_entries(api_client, casper, basil):
    yesterday = timezone.localdate() - datetime.timedelta(days=1)

    response = api_client.get(reverse('trial-balance'), {'as_of': yesterday.isoformat()})

    assert response.status_code == status.HTTP_200_OK
    assert response.data['as_of'] == yesterday.isoformat()
    assert response.data['totals'] == [
        {'entity': default_entity().pk, 'currency': 'USD', 'debit_minor': 0, 'credit_minor': 0}
    ]

    response = api_client.get(reverse('trial-balance'), {'as_of': 'yesterday'})
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_trial_balance_endpoint_runs_a_constant_number_of_queries(api_client, casper, basil, django_assert_num_queries):
    with django_assert_num_queries(1):
        api_client.get(reverse('trial-balance'))

    for number in range(20):
        account = open_account(f'Account {number}', balance_minor=100)
        transfer(account.pk, basil.pk, 50)

    with django_assert_num_queries(1):
        response = api_client.get(reverse('trial-balance'))
    assert len(response.data['accounts']) == 23


# Refusals


def test_every_domain_error_has_a_status():
    assert set(ERROR_STATUS) == set(DomainError.__subclasses__())
