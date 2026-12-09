"""
Running the service: metrics, request ids, tracing, error reporting, tokens
that expire, a rate limit, and the scheduled purge.
"""

import datetime
import logging

import pytest
from django.core.cache import cache
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from prometheus_client import REGISTRY
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient
from rest_framework.throttling import UserRateThrottle

from accounts import observability, tasks
from accounts.models import IdempotencyKey
from accounts.tests.conftest import make_user
from accounts.usecases import transfer
from financial_services import telemetry

pytestmark = pytest.mark.django_db


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0


def transfer_payload(casper, basil, amount_minor=100):
    return {'from_account': casper.pk, 'to_account': basil.pk, 'amount_minor': amount_minor}


# Metrics


def test_requests_and_refusals_are_counted_by_route_and_code(api_client, casper, basil):
    route = 'api/v1/transfers/?$'
    counted = sample('http_requests_total', method='POST', route=route, status='201')
    refused = sample('ledger_refusals_total', code='insufficient_funds')
    timed = sample('http_request_duration_seconds_count', method='POST', route=route)

    api_client.post(reverse('transfer-list'), transfer_payload(casper, basil))
    api_client.post(reverse('transfer-list'), transfer_payload(casper, basil, 10**9))

    # The route is the pattern, not the path: one series however many accounts there are.
    assert sample('http_requests_total', method='POST', route=route, status='201') == counted + 1
    assert sample('http_requests_total', method='POST', route=route, status='409') >= 1
    assert sample('ledger_refusals_total', code='insufficient_funds') == refused + 1
    assert sample('http_request_duration_seconds_count', method='POST', route=route) == timed + 2


@pytest.mark.django_db(transaction=True)
def test_an_entry_is_counted_when_it_commits_and_not_when_it_rolls_back(casper, basil):
    from django.db import transaction

    posted = sample('ledger_entries_posted_total')

    transfer(casper.pk, basil.pk, 100)
    assert sample('ledger_entries_posted_total') == posted + 1

    with pytest.raises(RuntimeError):
        with transaction.atomic():
            transfer(casper.pk, basil.pk, 100)
            raise RuntimeError('rolled back')
    assert sample('ledger_entries_posted_total') == posted + 1


def test_the_metrics_endpoint_needs_its_token(client, settings, casper):
    # No token configured: the endpoint does not exist.
    assert client.get('/metrics').status_code == 404

    settings.METRICS_TOKEN = 'scrape-me'
    assert client.get('/metrics').status_code == 401
    assert client.get('/metrics', headers={'Authorization': 'Bearer wrong'}).status_code == 401
    response = client.get('/metrics', headers={'Authorization': 'Bearer scrape-me'})
    assert response.status_code == 200
    body = response.content.decode()
    for name in (
        'http_requests_total',
        'http_request_duration_seconds',
        'ledger_entries_posted_total',
        'ledger_refusals_total',
        'db_retryable_errors_total',
        'task_failures_total',
        'http_throttled_total',
    ):
        assert f'# TYPE {name}' in body, name
    # Nothing in it names an account, a user or an amount.
    assert 'Casper' not in body


# Request ids


def test_every_response_has_a_request_id_and_the_log_lines_carry_it(api_client, anonymous_client, casper, caplog):
    given = api_client.get(reverse('account-list'), headers={'X-Request-ID': 'from-the-proxy-123'})
    made = api_client.get(reverse('account-list'))
    # Something that is not a plain id is not echoed into logs or headers.
    replaced = api_client.get(reverse('account-list'), headers={'X-Request-ID': 'x\r\nSet-Cookie: a=b'})

    assert given.headers['X-Request-ID'] == 'from-the-proxy-123'
    assert len(made.headers['X-Request-ID']) == 32
    assert 'Set-Cookie' not in replaced.headers['X-Request-ID'] and len(replaced.headers['X-Request-ID']) == 32

    # Django's own line about a refused request is written after the
    # middleware returns, and still carries the id.
    with caplog.at_level(logging.WARNING, logger='django.request'):
        refused = anonymous_client.get(reverse('account-list'), headers={'X-Request-ID': 'refused-1'})
    observability.RequestIdFilter().filter(caplog.records[-1])
    assert (refused.status_code, caplog.records[-1].request_id) == (401, 'refused-1')

    record = logging.LogRecord('test', logging.INFO, __file__, 1, 'message', None, None)
    token = observability.request_id.set('abc123')
    try:
        observability.RequestIdFilter().filter(record)
    finally:
        observability.request_id.reset(token)
    assert record.request_id == 'abc123'


# Tracing


@pytest.mark.django_db(transaction=True)
def test_a_request_is_traced_with_its_sql_statements_and_without_their_values(bookkeeper, casper, basil):
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    telemetry.configure_tracing(exporter=exporter)
    # The instrumentation wraps new database connections, not the open one.
    connection.close()
    try:
        client = APIClient()
        client.force_authenticate(bookkeeper)
        response = client.post(reverse('transfer-list'), transfer_payload(casper, basil, 4242))
        assert response.status_code == 201
    finally:
        telemetry.stop_tracing()
        connection.close()

    spans = exporter.get_finished_spans()
    request = next(span for span in spans if span.attributes.get('http.method') == 'POST')
    statements = [span for span in spans if span.attributes.get('db.system') == 'postgresql']
    assert request.attributes['http.status_code'] == 201
    assert request.attributes['http.route'].startswith('api/v1/transfers')
    # Every statement of the request is a child of the request's span.
    assert len(statements) >= 4
    assert {span.context.trace_id for span in statements} == {request.context.trace_id}
    inserts = [
        span.attributes['db.statement']
        for span in statements
        if 'INSERT INTO "journal_line"' in span.attributes['db.statement']
    ]
    assert inserts and all('4242' not in statement for statement in inserts)


# Error reporting


def test_an_unhandled_exception_is_reported_once_without_personal_data(bookkeeper, casper, basil, monkeypatch):
    import sentry_sdk

    from accounts import views

    events = []
    telemetry.configure_error_reporting(
        'https://key@example.invalid/1', before_send=lambda event, hint: events.append(event) or None
    )
    try:

        def crash(*args, **kwargs):
            raise RuntimeError('the ledger fell over')

        monkeypatch.setattr(views, 'transfer', crash)
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(bookkeeper)
        assert client.post(reverse('transfer-list'), transfer_payload(casper, basil)).status_code == 500
        # A refusal by a business rule is not an error and is not reported.
        monkeypatch.undo()
        assert client.post(reverse('transfer-list'), transfer_payload(casper, basil, 10**9)).status_code == 409
    finally:
        sentry_sdk.init()  # no DSN: reporting off again

    assert len(events) == 1
    exception = events[0]['exception']['values'][-1]
    assert (exception['type'], exception['value']) == ('RuntimeError', 'the ledger fell over')
    request = events[0].get('request', {})
    assert 'data' not in request and 'cookies' not in request
    assert 'email' not in events[0].get('user', {})


# Tokens


def test_a_token_expires(casper, settings):
    user = make_user('script')
    token = Token.objects.create(user=user)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')
    assert client.get(reverse('account-list')).status_code == 200

    Token.objects.filter(pk=token.pk).update(created=timezone.now() - datetime.timedelta(days=settings.TOKEN_TTL_DAYS))

    expired = client.get(reverse('account-list'))
    assert (expired.status_code, str(expired.data['detail'])) == (401, 'This token has expired.')


def test_rotating_a_token_replaces_it(casper):
    user = make_user('script')
    old = Token.objects.create(user=user)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Token {old.key}')

    rotated = client.post(reverse('token-rotate'))

    assert rotated.status_code == 200
    assert rotated.data['token'] != old.key
    assert rotated.data['expires_at'] > timezone.now() + datetime.timedelta(days=29)
    # The old one is gone at once; the new one works.
    assert client.get(reverse('account-list')).status_code == 401
    client.credentials(HTTP_AUTHORIZATION=f'Token {rotated.data["token"]}')
    assert client.get(reverse('account-list')).status_code == 200
    assert Token.objects.filter(user=user).count() == 1


def test_only_a_token_can_be_rotated(api_client, anonymous_client):
    # A session, or a forced login in a test, has no token.
    assert api_client.post(reverse('token-rotate')).status_code == 403
    assert anonymous_client.post(reverse('token-rotate')).status_code == 401


# Rate limit


def test_a_user_over_the_limit_gets_429_and_is_told_when_to_come_back(api_client, monkeypatch, casper):
    monkeypatch.setitem(UserRateThrottle.THROTTLE_RATES, 'user', '3/min')
    cache.clear()
    throttled = sample('http_throttled_total')

    statuses = [api_client.get(reverse('account-list')).status_code for _ in range(5)]
    refused = api_client.get(reverse('account-list'))

    assert statuses == [200, 200, 200, 429, 429]
    assert int(refused.headers['Retry-After']) > 0
    assert sample('http_throttled_total') == throttled + 3
    # Another user has their own count.
    other = APIClient()
    other.force_authenticate(make_user('other'))
    assert other.get(reverse('account-list')).status_code == 200


def test_an_address_that_keeps_failing_to_authenticate_is_turned_away(anonymous_client, api_client, settings, casper):
    settings.FAILED_AUTH_LIMIT_PER_MINUTE = 3
    guesses = APIClient()
    guesses.credentials(HTTP_AUTHORIZATION='Token not-a-token')

    statuses = [guesses.get(reverse('account-list')).status_code for _ in range(5)]

    # Three failures are answered as failures; after that the request is not looked at.
    assert statuses == [401, 401, 401, 429, 429]
    blocked = anonymous_client.get(reverse('account-list'))
    assert (blocked.status_code, blocked.headers['Retry-After']) == (429, '60')
    # It is the address that is blocked, so even valid credentials from it wait.
    assert api_client.get(reverse('account-list')).status_code == 429
    cache.clear()
    assert api_client.get(reverse('account-list')).status_code == 200
    # A successful request does not count, and neither does a refusal for lack of permission.
    assert [api_client.post(reverse('entity-list'), {}).status_code for _ in range(5)] == [403] * 5
    assert api_client.get(reverse('account-list')).status_code == 200


def test_the_address_is_the_proxys_word_only_when_the_proxy_is_trusted(rf, settings):
    from accounts.throttling import address

    request = rf.get('/', headers={'X-Forwarded-For': '203.0.113.9, 10.0.0.1'})
    assert address(request) == '127.0.0.1'
    settings.TRUST_PROXY_HEADERS = True
    assert address(request) == '203.0.113.9'


# The scheduled purge


def test_the_purge_runs_as_a_scheduled_task(api_client, casper, basil, settings):
    for key in ('old', 'new'):
        api_client.post(reverse('transfer-list'), transfer_payload(casper, basil), headers={'Idempotency-Key': key})
    IdempotencyKey.objects.filter(key='old').update(created_at=timezone.now() - datetime.timedelta(hours=49))

    assert tasks.purge_expired_idempotency_keys.apply().get() == 1

    assert list(IdempotencyKey.objects.values_list('key', flat=True)) == ['new']
    schedule = settings.CELERY_BEAT_SCHEDULE['purge-expired-idempotency-keys']
    assert (schedule['task'], schedule['schedule']) == (tasks.purge_expired_idempotency_keys.name, 86400)
