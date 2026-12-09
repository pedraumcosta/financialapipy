import datetime

from django.conf import settings
from django.utils import timezone
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import AuthenticationFailed


def expires_at(token):
    return token.created + datetime.timedelta(days=settings.TOKEN_TTL_DAYS)


class ExpiringTokenAuthentication(TokenAuthentication):
    """
    DRF's token authentication, with an end date. A token is good for
    TOKEN_TTL_DAYS from the day it was made; after that it is refused, and
    its holder gets a new one from someone who can make it. Before that, the
    holder can swap it for a fresh one at POST /api/v1/token/rotate.
    """

    def authenticate_credentials(self, key):
        user, token = super().authenticate_credentials(key)
        if expires_at(token) <= timezone.now():
            raise AuthenticationFailed('This token has expired.')
        return user, token
