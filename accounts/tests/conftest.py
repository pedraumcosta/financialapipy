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


@pytest.fixture(autouse=True, scope='session')
def tasks_run_in_process():
    """No broker in the tests: a task runs where it is sent, whatever the environment says."""
    from financial_services.celery import app

    app.conf.task_always_eager = True
    app.conf.task_eager_propagates = True
