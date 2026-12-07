import pytest
from django.urls import reverse
from rest_framework import status
from accounts.models import Account
from accounts.serializers import AccountSerializer

pytestmark = pytest.mark.django_db


@pytest.fixture
def casper():
    return Account.objects.create(name='Casper', balance=1000.0)


@pytest.fixture
def basil():
    return Account.objects.create(name='Basil', balance=650.25)


def account_url(pk):
    return reverse('get_delete_update_account', kwargs={'pk': pk})


# GET all accounts

def test_get_all_accounts(api_client, casper, basil):
    Account.objects.create(name='Watson', balance=700.0)
    Account.objects.create(name='James', balance=250.0)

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
    response = api_client.post(reverse('get_post_accounts'), {'name': 'Baptist', 'balance': 400.0})

    assert response.status_code == status.HTTP_201_CREATED


def test_create_invalid_account(api_client):
    response = api_client.post(reverse('get_post_accounts'), {'name': '', 'balance': 600.0})

    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_create_account_with_negative_balance(api_client):
    response = api_client.post(reverse('get_post_accounts'), {'name': 'John', 'balance': -600.0})

    assert response.status_code == status.HTTP_400_BAD_REQUEST


# PUT an existing account

def test_valid_update_account(api_client, casper):
    response = api_client.put(account_url(casper.pk), {'name': 'Casper', 'balance': 200.0})

    assert response.status_code == status.HTTP_204_NO_CONTENT


def test_invalid_update_account(api_client, casper):
    response = api_client.put(account_url(casper.pk), {'name': '', 'balance': 400.0})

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
    assert response.data['balance'] == 900.0

    response = api_client.get(account_url(basil.pk))
    assert response.status_code == status.HTTP_200_OK
    assert response.data['balance'] == 750.25
