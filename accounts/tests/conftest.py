import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from rest_framework.test import APIClient

from accounts.usecases import open_account


def make_user(username, *permissions):
    user = get_user_model().objects.create_user(username)
    user.user_permissions.set(
        Permission.objects.filter(
            content_type__app_label='accounts',
            codename__in=permissions,
        )
    )
    return user


def client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


@pytest.fixture
def bookkeeper(db):
    """A user who may post and reverse."""
    return make_user('bookkeeper', 'post_entries', 'reverse_entries')


@pytest.fixture
def api_client(bookkeeper):
    return client_for(bookkeeper)


@pytest.fixture
def reader_client(db):
    """A user who is logged in and has no permission to write."""
    return client_for(make_user('reader'))


@pytest.fixture
def anonymous_client():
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


@pytest.fixture(autouse=True)
def rate_limit_starts_at_zero():
    """The rate limiter counts in the cache; one test's requests are not the next one's."""
    from django.core.cache import cache

    cache.clear()
