import pytest
from rest_framework.test import APIClient
from accounts.models import Account


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def casper(db):
    return Account.objects.create(name='Casper', balance_minor=100000)


@pytest.fixture
def basil(db):
    return Account.objects.create(name='Basil', balance_minor=65025)
