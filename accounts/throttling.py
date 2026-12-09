"""
A limit on failed authentication.

DRF's throttles run after authentication, so a caller with no credentials,
or wrong ones, is refused with 401 before any throttle counts it. That is
the caller who is guessing tokens. This middleware counts 401s per address
and, past the limit, answers 429 without looking at the request.
"""

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse

WINDOW_SECONDS = 60


def address(request):
    if settings.TRUST_PROXY_HEADERS:
        # The proxy appends the address it saw; the first entry is the client.
        forwarded = request.headers.get('X-Forwarded-For', '')
        if forwarded:
            return forwarded.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', 'unknown')


class FailedAuthenticationLimit:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        key = f'failed-auth:{address(request)}'
        if (cache.get(key) or 0) >= settings.FAILED_AUTH_LIMIT_PER_MINUTE:
            response = JsonResponse(
                {'detail': 'Too many requests with missing or wrong credentials. Try again later.'}, status=429
            )
            response['Retry-After'] = str(WINDOW_SECONDS)
            return response
        response = self.get_response(request)
        if response.status_code == 401:
            # add() sets the count and its expiry only if there is none: the
            # window starts at the first failure and is not extended by later ones.
            cache.add(key, 0, WINDOW_SECONDS)
            cache.incr(key)
        return response
