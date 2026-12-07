import pytest
from django.urls import reverse
from rest_framework import status
from accounts.models import Account, Transfer
from accounts.serializers import AccountSerializer, TransferSerializer

pytestmark = pytest.mark.django_db


def account_url(pk):
    return reverse('get_delete_update_account', kwargs={'pk': pk})


# GET all accounts

def test_get_all_accounts(api_client, casper, basil):
    Account.objects.create(name='Watson', balance_minor=70000)
    Account.objects.create(name='James', balance_minor=25000)

    response = api_client.get(reverse('get_post_accounts'))

    serializer = AccountSerializer(Account.objects.all(), many=True)
    assert response.status_code == status.HTTP_200_OK
    assert response.data == serializer.data


# GET a single account

def test_get_valid_single_account(api_client, casper, basil):
    response = api_client.get(account_url(casper.pk))

    assert response.status_code == status.HTTP_200_OK
    assert response.data == AccountSerializer(casper).data


def test_get_invalid_single_account(api_client, casper):
    response = api_client.get(account_url(casper.pk + 1))

    assert response.status_code == status.HTTP_404_NOT_FOUND


# POST a new account

def test_create_valid_account(api_client):
    response = api_client.post(reverse('get_post_accounts'), {'name': 'Baptist', 'balance_minor': 40000})

    assert response.status_code == status.HTTP_201_CREATED
    account = Account.objects.get()
    assert response.data['id'] == account.pk
    assert (account.name, account.balance_minor, account.currency) == ('Baptist', 40000, 'USD')


def test_create_account_without_a_balance_starts_at_zero(api_client):
    response = api_client.post(reverse('get_post_accounts'), {'name': 'Baptist', 'currency': 'EUR'})

    assert response.status_code == status.HTTP_201_CREATED
    assert response.data['balance_minor'] == 0
    assert response.data['currency'] == 'EUR'


@pytest.mark.parametrize('payload', [
    {'name': '', 'balance_minor': 60000},
    {'balance_minor': 60000},
    {'name': 'John', 'balance_minor': -60000},
    {'name': 'John', 'balance_minor': 600.5},
    {'name': 'John', 'balance_minor': 'plenty'},
    {'name': 'John', 'currency': 'usd'},
    {'name': 'John', 'currency': 'EURO'},
])
def test_create_invalid_account(api_client, payload):
    response = api_client.post(reverse('get_post_accounts'), payload)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not Account.objects.exists()


# PUT an existing account

def test_valid_update_account(api_client, casper):
    response = api_client.put(account_url(casper.pk), {'name': 'Casper', 'balance_minor': 20000})

    assert response.status_code == status.HTTP_204_NO_CONTENT


def test_invalid_update_account(api_client, casper):
    response = api_client.put(account_url(casper.pk), {'name': '', 'balance_minor': 40000})

    assert response.status_code == status.HTTP_400_BAD_REQUEST


# DELETE an existing account

def test_valid_delete_account(api_client, casper):
    response = api_client.delete(account_url(casper.pk))

    assert response.status_code == status.HTTP_204_NO_CONTENT


def test_invalid_delete_account(api_client, casper):
    response = api_client.delete(account_url(casper.pk + 1))

    assert response.status_code == status.HTTP_404_NOT_FOUND


# POST a transfer

def post_transfer(api_client, from_account, to_account, amount_minor):
    return api_client.post(reverse('post_transfer'), {
        'from_account': from_account,
        'to_account': to_account,
        'amount_minor': amount_minor,
    })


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
    response = post_transfer(api_client, casper.pk, casper.pk + 1, 10000)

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


@pytest.mark.parametrize('payload', [
    {},
    {'from_account': 1, 'to_account': 2},
    {'from_account': 1, 'to_account': 2, 'amount_minor': 100.5},
    {'from_account': 1, 'to_account': 2, 'amount_minor': 'plenty'},
    {'from_account': 'casper', 'to_account': 2, 'amount_minor': 100},
])
def test_transfer_with_a_malformed_body(api_client, payload):
    response = api_client.post(reverse('post_transfer'), payload)

    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_transfer_is_not_available_over_get(api_client, casper, basil):
    response = api_client.get(reverse('post_transfer'))
    assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    # The 2021 route, which moved money on a GET.
    response = api_client.get(f'/api/v1/transfer/{casper.pk}/{basil.pk}/10000')
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert balance_of(casper) == 100000
