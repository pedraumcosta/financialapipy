"""
Idempotency-Key for POST endpoints: the same request, sent twice, has one
effect and gets the same response both times.

    first request            the view runs; its response is stored with the key
    same key, same request   the stored response, with Idempotent-Replayed: true
    same key, other request  422 idempotency_key_reused
    same key, first one is   409 idempotency_key_in_use
      still running

The key, the work and the stored response are one transaction. A request
that fails half-way leaves neither the work nor the key, so the client can
send it again. "Still running" is an advisory lock on the key, held by that
transaction: it needs no row, so it cannot be left behind by a crash.

A response is stored whenever the view ran to a decision: a success, or a
refusal by a business rule (which will be replayed even if the rule would
now pass; a new attempt needs a new key). A 400 for a body that could not
be read, and any 5xx, are not stored.
"""

import datetime
import hashlib
import json
from functools import wraps

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from accounts.api_errors import error_response
from accounts.errors import DomainError
from accounts.locks import try_advisory_lock
from accounts.models import IdempotencyKey

HEADER = 'Idempotency-Key'
REPLAYED_HEADER = 'Idempotent-Replayed'
MAX_KEY_LENGTH = 255
REPLAY_WINDOW = datetime.timedelta(hours=48)


def fingerprint(request):
    body = json.dumps(request.data, sort_keys=True, separators=(',', ':'), cls=DjangoJSONEncoder)
    material = '\n'.join([request.method, request.path, body])
    return hashlib.sha256(material.encode()).hexdigest()


def refusal(code, detail, http_status):
    return Response({'code': code, 'detail': detail}, status=http_status)


def idempotent(view):
    """
    Honour Idempotency-Key on a POST method of a DRF view. Without the header
    the method runs as before. A key belongs to the authenticated user.
    """

    @wraps(view)
    def wrapper(self, request, *args, **kwargs):
        key = request.headers.get(HEADER)
        if key is None or request.method != 'POST':
            return view(self, request, *args, **kwargs)
        if not 1 <= len(key) <= MAX_KEY_LENGTH:
            return refusal(
                'invalid_idempotency_key',
                f'{HEADER} must be between 1 and {MAX_KEY_LENGTH} characters.',
                status.HTTP_400_BAD_REQUEST,
            )
        request_fingerprint = fingerprint(request)

        with transaction.atomic():
            if not try_advisory_lock(f'idempotency-key:{request.user.pk}:{key}'):
                return refusal(
                    'idempotency_key_in_use',
                    'A request with this key is still being processed.',
                    status.HTTP_409_CONFLICT,
                )
            # Read after the lock: under READ COMMITTED this statement sees
            # whatever the previous holder of the lock committed.
            stored = IdempotencyKey.objects.filter(user=request.user, key=key).first()
            if stored and stored.created_at < timezone.now() - REPLAY_WINDOW:
                stored.delete()
                stored = None
            if stored:
                if stored.request_fingerprint != request_fingerprint:
                    return refusal(
                        'idempotency_key_reused',
                        'This key was used for a different request.',
                        status.HTTP_422_UNPROCESSABLE_ENTITY,
                    )
                response = Response(stored.response_body, status=stored.response_status)
                response[REPLAYED_HEADER] = 'true'
                return response

            # A use case that refuses has already rolled back its own
            # savepoint, so the refusal can be stored. Any other exception
            # takes this whole transaction with it.
            try:
                response = view(self, request, *args, **kwargs)
            except DomainError as error:
                response = error_response(error)
            if response.status_code != status.HTTP_400_BAD_REQUEST and response.status_code < 500:
                IdempotencyKey.objects.create(
                    user=request.user,
                    key=key,
                    request_fingerprint=request_fingerprint,
                    response_status=response.status_code,
                    response_body=json.loads(json.dumps(response.data, cls=DjangoJSONEncoder)),
                )
            return response

    return wrapper


def purge_expired_keys():
    """Delete keys older than the replay window and return how many there were."""
    deleted, _ = IdempotencyKey.objects.filter(created_at__lt=timezone.now() - REPLAY_WINDOW).delete()
    return deleted
