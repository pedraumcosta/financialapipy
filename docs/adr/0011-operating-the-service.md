# 11. Operating the service

- Status: accepted (2026-12-09). Implemented on `modernize/m13-operations`.
- Date: 2026-12-09

## Context

After milestone 5 the service could be built and started, and said nothing about itself except log lines. A failure reached nobody, a slow request looked like any other, a token never expired, one caller could ask as often as it liked, and what was installed in the image was whatever pip resolved that day. This record covers the answers and, for each, what was left out.

## Decision 1: a few metrics with bounded labels

`GET /metrics` serves Prometheus metrics: requests by method, route and status; a latency histogram by method and route; entries posted; refusals by code; database retries; tasks that failed for good; requests turned away by the rate limit.

Every label has a small, fixed set of values. The route is the URL pattern, not the path: one series for `accounts/<id>` however many accounts there are. A label that can take any value creates a series per value, and that is the usual way a metrics system is brought down by the thing it watches.

An entry is counted in `on_commit`, so a posting that rolls back is not counted.

The endpoint answers only to a bearer token from the environment and does not exist when none is set. It is exempt from the HTTPS redirect, like the health check, because it is scraped from inside the network. Under gunicorn each worker process writes its numbers to files and the endpoint adds them up; the image sets that up.

## Decision 2: a request id on every log line

Each request gets an id: the caller's `X-Request-ID` if it sent a plain one, or a new one. It is on every log line written while the request is served and on the response. A header is outside input, so anything that is not short and alphanumeric is replaced, not echoed.

The first version reset the id when the middleware returned. Under the real server the log line for a refused request showed no id: Django writes that line after the middleware chain has returned. The id is now left set until the thread's next request replaces it, and a test reads it off that line.

## Decision 3: tracing and error reporting are optional and say little

With `OTEL_EXPORTER_OTLP_ENDPOINT` set, Django, psycopg and Celery are instrumented with OpenTelemetry and spans go to a collector. A test runs a transfer with an in-memory exporter and checks that every SQL statement of the request is a child of the request's span, and that the amount transferred appears in none of them: statements are recorded with placeholders, not values.

With `SENTRY_DSN` set, unhandled exceptions are reported. Before an event leaves it is stripped of the request body, cookies, query string, credentials and anything about the user beyond an id. A refusal by a business rule is not an exception and is not reported; a test checks both.

Neither is needed to run or test the service, and neither is switched on by default. Sentry receives exceptions only; request traces go through OpenTelemetry, so that one path carries them.

## Decision 4: tokens expire and can be rotated

A token is refused `TOKEN_TTL_DAYS` (30) after it was made. `POST /api/v1/token/rotate` swaps the token a request was made with for a new one in a single transaction; the old one stops working at once.

This is still DRF's token: one per user, stored as it is, sent on every request. It is not OAuth, there are no scopes and no refresh tokens. The expiry bounds how long a leaked token is useful, and rotation lets a holder replace one without an administrator.

## Decision 5: two rate limits, because one does not reach the caller who matters

DRF's throttle limits each user to `THROTTLE_USER` (600 a minute); over it is 429 with `Retry-After`.

The plan was a second DRF throttle for callers without credentials. It never ran: DRF authenticates before it throttles, so such a caller gets 401 and is never counted. That caller is the one guessing tokens. A middleware now counts 401s per address and, past `FAILED_AUTH_LIMIT_PER_MINUTE` (20), answers 429 without looking at the request. The address is the proxy's `X-Forwarded-For` only when the proxy is trusted.

The limit is per address, so users behind one address share it, and an attacker with many addresses is not stopped. It is counted in the cache: in Redis when one is configured, otherwise in each process's memory, where each process counts on its own.

## Decision 6: what is installed is written down, with hashes

`requirements.txt` still names the direct dependencies. `requirements.lock`, generated from it by `pip-compile --generate-hashes`, names every package and the hash of each file that may be installed for it. The image installs from the lock with `--require-hashes`, so a package that changed after it was locked is refused.

CI regenerates the lock and fails if it differs from the one committed, and runs `pip-audit` against it. On the day of writing the scan reported no known vulnerability in the 59 packages.

Nothing opens a pull request when a dependency has a new version; that needs a service outside the repository.

## Decision 7: the purge is scheduled

Expired idempotency keys are deleted by a Celery task that Celery beat sends once a day. The Compose profile has a `beat` service. One instance only: two would send every scheduled task twice.

## Consequences

- The type check now covers the whole application (43 files), not only the service layer. Tests and migrations are not checked.
- Nothing here alerts anyone. The metrics exist to be scraped and the errors to be sent; the rules that turn them into a page are outside the repository.
- There are no dashboards, no log aggregation and no audit log of reads.
