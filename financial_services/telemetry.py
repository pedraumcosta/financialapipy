"""
Tracing and error reporting. Both are off unless the environment turns them
on, and neither is needed to run or test the service.

- OTEL_EXPORTER_OTLP_ENDPOINT: send a trace of each request (the request,
  its SQL statements, the tasks it sends) to an OpenTelemetry collector.
- SENTRY_DSN: report unhandled exceptions to Sentry or anything that speaks
  its protocol.
"""

import os

_tracing_on = False


def configure_tracing(exporter=None):
    """Instrument Django, psycopg and Celery. `exporter` is for tests; otherwise spans go out over OTLP."""
    global _tracing_on
    if _tracing_on:
        return None
    from opentelemetry import trace
    from opentelemetry.instrumentation.celery import CeleryInstrumentor
    from opentelemetry.instrumentation.django import DjangoInstrumentor
    from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    provider = TracerProvider(
        resource=Resource.create({'service.name': os.environ.get('OTEL_SERVICE_NAME', 'financialapipy')})
    )
    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    else:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    DjangoInstrumentor().instrument(tracer_provider=provider)
    # The SQL text is recorded; its parameters are not. Amounts and names stay out of traces.
    PsycopgInstrumentor().instrument(tracer_provider=provider, enable_commenter=False)
    CeleryInstrumentor().instrument(tracer_provider=provider)
    _tracing_on = True
    return provider


def stop_tracing():
    global _tracing_on
    if not _tracing_on:
        return
    from opentelemetry.instrumentation.celery import CeleryInstrumentor
    from opentelemetry.instrumentation.django import DjangoInstrumentor
    from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor

    DjangoInstrumentor().uninstrument()
    PsycopgInstrumentor().uninstrument()
    CeleryInstrumentor().uninstrument()
    _tracing_on = False


def scrubbed(event, hint):
    """
    What leaves the building: the exception, where it happened and which
    route was asked for. Not the body of the request, its cookies or its
    credentials, and nothing about the user beyond an id. This is a ledger.
    """
    request = event.get('request') or {}
    for key in ('data', 'cookies', 'query_string'):
        request.pop(key, None)
    headers = request.get('headers') or {}
    for name in list(headers):
        if name.lower() in ('authorization', 'cookie', 'idempotency-key', 'x-csrftoken'):
            headers.pop(name)
    user = event.get('user') or {}
    for key in ('email', 'username', 'ip_address'):
        user.pop(key, None)
    return event


def configure_error_reporting(dsn, before_send=None):
    import sentry_sdk

    def send(event, hint):
        event = scrubbed(event, hint)
        return before_send(event, hint) if before_send else event

    sentry_sdk.init(
        dsn=dsn,
        environment=os.environ.get('SENTRY_ENVIRONMENT', 'production'),
        # Exceptions only: performance traces are OpenTelemetry's job here.
        traces_sample_rate=0,
        max_request_body_size='never',
        before_send=send,
    )


def configure_from_environment():
    """Called once per process, by the WSGI entry point and by the Celery app."""
    if os.environ.get('SENTRY_DSN'):
        configure_error_reporting(os.environ['SENTRY_DSN'])
    if os.environ.get('OTEL_EXPORTER_OTLP_ENDPOINT'):
        configure_tracing()
