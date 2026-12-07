import pytest
from django.urls import reverse
from rest_framework import status
from accounts.models import Account
from accounts.serializers import AccountSerializer

pytestmark = pytest.mark.django_db


@pytest.fixture
def casper():
    return Account.objects.create(name='Casper', balance_minor=100000)


@pytest.fixture
def basil():
    return Account.objects.create(name='Basil', balance_minor=65025)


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


# Transfer between accounts

def test_transfer(api_client, casper, basil):
    response = api_client.get(reverse(
        'get_transfer',
        kwargs={'from_account': casper.pk, 'to_account': basil.pk, 'amount': '10000'}
    ))
    assert response.status_code == status.HTTP_201_CREATED

    response = api_client.get(account_url(casper.pk))
    assert response.status_code == status.HTTP_200_OK
    assert response.data['balance_minor'] == 90000

    response = api_client.get(account_url(basil.pk))
    assert response.status_code == status.HTTP_200_OK
    assert response.data['balance_minor'] == 75025
