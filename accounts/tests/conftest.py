import pytest
from rest_framework.test import APIClient
from accounts.usecases import open_account


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def casper(db):
    return open_account('Casper', balance_minor=100000)


@pytest.fixture
def basil(db):
    return open_account('Basil', balance_minor=65025)
