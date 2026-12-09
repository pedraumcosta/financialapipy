import datetime
import threading

import pytest
from django.core.management import call_command
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts import ledger, views
from accounts.models import Account, IdempotencyKey, JournalEntry, Transfer
from accounts.tests.conftest import client_for, make_user

pytestmark = pytest.mark.django_db

TIMEOUT = 10


def post_transfer(client, from_account, to_account, amount_minor, key=None):
    headers = {'Idempotency-Key': key} if key is not None else {}
    return client.post(
        reverse('transfer-list'),
        {
            'from_account': from_account.pk,
            'to_account': to_account.pk,
            'amount_minor': amount_minor,
        },
        headers=headers,
    )


def balance_of(account):
    return Account.objects.get(pk=account.pk).balance_minor


def test_same_key_same_payload_returns_the_stored_response_and_creates_one_entry(api_client, casper, basil):
    entries = JournalEntry.objects.count()

    first = post_transfer(api_client, casper, basil, 10000, key='order-42')
    second = post_transfer(api_client, casper, basil, 10000, key='order-42')

    assert (first.status_code, second.status_code) == (201, 201)
    assert second.json() == first.json()
    assert 'Idempotent-Replayed' not in first.headers
    assert second.headers['Idempotent-Replayed'] == 'true'
    assert Transfer.objects.count() == 1
    assert JournalEntry.objects.count() == entries + 1
    assert balance_of(casper) == 90000


def test_without_a_key_the_same_request_is_executed_twice(api_client, casper, basil):
    post_transfer(api_client, casper, basil, 10000)
    post_transfer(api_client, casper, basil, 10000)

    assert Transfer.objects.count() == 2
    assert not IdempotencyKey.objects.exists()


def test_same_key_different_payload_is_422(api_client, casper, basil):
    post_transfer(api_client, casper, basil, 10000, key='order-42')

    response = post_transfer(api_client, casper, basil, 10001, key='order-42')

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.data['code'] == 'idempotency_key_reused'
    assert Transfer.objects.count() == 1


def test_same_key_on_another_endpoint_is_422(api_client, casper, basil):
    post_transfer(api_client, casper, basil, 10000, key='order-42')

    response = api_client.post(
        reverse('account-list'),
        {'name': 'New'},
        headers={'Idempotency-Key': 'order-42'},
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert not Account.objects.filter(name='New').exists()


def test_the_order_of_the_fields_in_the_body_does_not_matter(api_client, casper, basil):
    url = reverse('transfer-list')
    headers = {'Idempotency-Key': 'order-42'}
    api_client.post(url, {'from_account': casper.pk, 'to_account': basil.pk, 'amount_minor': 1}, headers=headers)

    response = api_client.post(
        url,
        {'amount_minor': 1, 'to_account': basil.pk, 'from_account': casper.pk},
        headers=headers,
    )

    assert response.status_code == status.HTTP_201_CREATED
    assert Transfer.objects.count() == 1


def test_a_refusal_is_stored_and_replayed_even_when_it_would_now_pass(api_client, casper, basil):
    first = post_transfer(api_client, basil, casper, 70000, key='order-42')
    assert first.data['code'] == 'insufficient_funds'
    post_transfer(api_client, casper, basil, 10000)  # now Basil could pay

    second = post_transfer(api_client, basil, casper, 70000, key='order-42')

    assert (second.status_code, second.json()) == (status.HTTP_409_CONFLICT, first.json())
    assert Transfer.objects.count() == 1
    # A new key is a new attempt.
    assert post_transfer(api_client, basil, casper, 70000, key='order-43').status_code == 201


def test_a_malformed_body_is_not_stored(api_client, casper, basil):
    url = reverse('transfer-list')
    headers = {'Idempotency-Key': 'order-42'}

    assert api_client.post(url, {'from_account': casper.pk}, headers=headers).status_code == 400

    assert not IdempotencyKey.objects.exists()


def test_a_request_that_crashes_stores_neither_the_work_nor_the_key(bookkeeper, casper, basil, monkeypatch):
    client = APIClient(raise_request_exception=False)
    client.force_authenticate(bookkeeper)

    def crash_after_the_transfer(*args, **kwargs):
        real_transfer(*args, **kwargs)
        raise RuntimeError('the process died')

    real_transfer = views.transfer
    monkeypatch.setattr(views, 'transfer', crash_after_the_transfer)
    assert post_transfer(client, casper, basil, 10000, key='order-42').status_code == 500
    assert not Transfer.objects.exists()
    assert not IdempotencyKey.objects.exists()

    monkeypatch.undo()
    assert post_transfer(client, casper, basil, 10000, key='order-42').status_code == 201
    assert Transfer.objects.count() == 1


@pytest.mark.parametrize('key', ['', 'k' * 256])
def test_a_key_of_the_wrong_length_is_400(api_client, casper, basil, key):
    response = post_transfer(api_client, casper, basil, 10000, key=key)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data['code'] == 'invalid_idempotency_key'
    assert not Transfer.objects.exists()


def test_a_key_is_forgotten_after_48_hours(api_client, casper, basil):
    post_transfer(api_client, casper, basil, 10000, key='order-42')
    two_days_ago = timezone.now() - datetime.timedelta(hours=48, seconds=1)
    IdempotencyKey.objects.update(created_at=two_days_ago)

    response = post_transfer(api_client, casper, basil, 10000, key='order-42')

    assert 'Idempotent-Replayed' not in response.headers
    assert Transfer.objects.count() == 2
    assert IdempotencyKey.objects.get().created_at > two_days_ago


def test_purge_command_deletes_only_expired_keys(api_client, casper, basil, capsys):
    post_transfer(api_client, casper, basil, 1, key='old')
    IdempotencyKey.objects.update(created_at=timezone.now() - datetime.timedelta(hours=49))
    post_transfer(api_client, casper, basil, 1, key='new')

    call_command('purge_idempotency_keys')

    assert 'Deleted 1 expired keys.' in capsys.readouterr().out
    assert list(IdempotencyKey.objects.values_list('key', flat=True)) == ['new']


def test_opening_an_account_honours_the_key(api_client):
    url = reverse('account-list')
    payload = {'name': 'Baptist', 'balance_minor': 40000}

    first = api_client.post(url, payload, headers={'Idempotency-Key': 'open-1'})
    second = api_client.post(url, payload, headers={'Idempotency-Key': 'open-1'})

    assert second.json() == first.json()
    assert Account.objects.filter(name='Baptist').count() == 1
    assert ledger.balance_of(Account.objects.get(code='OPENING-USD')) == 40000


# Concurrency: real transactions, one connection per request


class Request(threading.Thread):
    def __init__(self, user, *arguments, **keywords):
        super().__init__(daemon=True)
        self.user = user
        self.arguments = arguments
        self.keywords = keywords
        self.response = None

    def run(self):
        try:
            self.response = post_transfer(client_for(self.user), *self.arguments, **self.keywords)
        finally:
            connection.close()


@pytest.mark.django_db(transaction=True)
def test_a_second_request_while_the_first_is_in_flight_is_409(bookkeeper, casper, basil, monkeypatch):
    in_flight = threading.Event()
    finish = threading.Event()
    real_transfer = views.transfer

    def transfer_and_wait(*args, **kwargs):
        record = real_transfer(*args, **kwargs)
        in_flight.set()
        finish.wait(TIMEOUT)
        return record

    monkeypatch.setattr(views, 'transfer', transfer_and_wait)
    first = Request(bookkeeper, casper, basil, 10000, key='order-42')
    try:
        first.start()
        assert in_flight.wait(TIMEOUT)
        second = post_transfer(client_for(bookkeeper), casper, basil, 10000, key='order-42')
    finally:
        finish.set()
        first.join(TIMEOUT)

    # Refused at once: it did not wait for the first to finish.
    assert second.status_code == status.HTTP_409_CONFLICT
    assert second.data['code'] == 'idempotency_key_in_use'
    assert first.response.status_code == status.HTTP_201_CREATED
    assert Transfer.objects.count() == 1

    # Once the first has committed, the same request is a replay.
    third = post_transfer(client_for(bookkeeper), casper, basil, 10000, key='order-42')
    assert (third.status_code, third.json()) == (201, first.response.json())


@pytest.mark.django_db(transaction=True)
def test_sixteen_concurrent_posts_with_one_key_create_one_entry(bookkeeper, casper, basil):
    entries = JournalEntry.objects.count()
    requests = [Request(bookkeeper, casper, basil, 100, key='order-42') for _ in range(16)]
    for request in requests:
        request.start()
    for request in requests:
        request.join(TIMEOUT)

    statuses = [request.response.status_code for request in requests]
    created = [request.response for request in requests if request.response.status_code == 201]
    # Each got the transfer, or was told one was in flight; nobody made a second.
    assert set(statuses) <= {201, 409}
    assert len(created) >= 1
    assert len({response.json()['id'] for response in created}) == 1
    assert Transfer.objects.count() == 1
    assert JournalEntry.objects.count() == entries + 1
    assert (balance_of(casper), balance_of(basil)) == (99900, 65125)


@pytest.mark.django_db(transaction=True)
def test_sixteen_concurrent_posts_without_a_key_create_sixteen_entries(bookkeeper, casper, basil):
    requests = [Request(bookkeeper, casper, basil, 100) for _ in range(16)]
    for request in requests:
        request.start()
    for request in requests:
        request.join(TIMEOUT)

    assert Transfer.objects.count() == 16


def test_a_key_belongs_to_the_user_who_sent_it(api_client, casper, basil):
    other = client_for(make_user('other', 'post_entries'))
    first = post_transfer(api_client, casper, basil, 10000, key='order-42')

    # The same key and the same body from another user is another request.
    second = post_transfer(other, casper, basil, 10000, key='order-42')

    assert second.status_code == status.HTTP_201_CREATED
    assert 'Idempotent-Replayed' not in second.headers
    assert second.json()['id'] != first.json()['id']
    assert Transfer.objects.count() == 2
    assert IdempotencyKey.objects.count() == 2
