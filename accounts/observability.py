"""
What the running service tells the outside: counters and timings for
Prometheus, and a request id that ties one request's log lines together.

The metrics are few and their labels are bounded: the route pattern, not the
path; the refusal code, not the message. A label that can take any value
makes a time series per value, and that is how a metrics system falls over.
"""

import contextvars
import logging
import os
import time
import uuid

from django.conf import settings
from django.http import HttpResponse, HttpResponseNotFound
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest, multiprocess

REQUESTS = Counter('http_requests_total', 'Requests answered.', ['method', 'route', 'status'])
LATENCY = Histogram(
    'http_request_duration_seconds',
    'Time to answer a request.',
    ['method', 'route'],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
ENTRIES_POSTED = Counter('ledger_entries_posted_total', 'Journal entries committed.')
REFUSALS = Counter('ledger_refusals_total', 'Requests refused by a business rule.', ['code'])
RETRYABLE_ERRORS = Counter(
    'db_retryable_errors_total',
    'Requests answered 503 because the database asked for a retry.',
    ['reason'],
)
TASK_FAILURES = Counter('task_failures_total', 'Background tasks that failed for good.', ['task'])
THROTTLED = Counter('http_throttled_total', 'Requests turned away by the rate limit.')

request_id = contextvars.ContextVar('request_id', default='-')


class RequestIdFilter(logging.Filter):
    """Puts the id of the request being served on every log record."""

    def filter(self, record):
        record.request_id = request_id.get()
        return True


class RequestMiddleware:
    """
    Gives each request an id and measures it.

    The id is the caller's X-Request-ID when it sent one (a proxy usually
    does), or a new one. It goes on every log line written while the request
    is served and back on the response, so a client's report, a proxy's log
    and this service's log can be matched.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        given = request.headers.get('X-Request-ID', '')
        # A header is outside input: keep it short and plain before it reaches a log.
        current = given[:64] if given.isascii() and given.replace('-', '').isalnum() else uuid.uuid4().hex
        # Set and left set: Django logs a refused request after the middleware
        # has returned, and that line should carry the id too. The next
        # request this thread serves replaces it.
        request_id.set(current)
        started = time.perf_counter()
        try:
            response = self.get_response(request)
        finally:
            elapsed = time.perf_counter() - started
            match = request.resolver_match
            route = match.route if match else 'unmatched'
            LATENCY.labels(request.method, route).observe(elapsed)
        REQUESTS.labels(request.method, route, response.status_code).inc()
        if response.status_code == 429:
            THROTTLED.inc()
        response['X-Request-ID'] = current
        return response


def metrics(request):
    """
    The metrics, for a Prometheus server to scrape. Not public: it answers
    only to the token in METRICS_TOKEN, and does not exist when none is set.
    """
    expected = settings.METRICS_TOKEN
    if not expected:
        return HttpResponseNotFound()
    if request.headers.get('Authorization') != f'Bearer {expected}':
        return HttpResponse(status=401, headers={'WWW-Authenticate': 'Bearer'})
    if os.environ.get('PROMETHEUS_MULTIPROC_DIR'):
        # Several worker processes: each writes its numbers to files in that
        # directory, and this adds them up.
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return HttpResponse(generate_latest(registry), content_type=CONTENT_TYPE_LATEST)
    return HttpResponse(generate_latest(), content_type=CONTENT_TYPE_LATEST)
