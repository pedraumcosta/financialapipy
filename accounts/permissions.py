"""
Who may do what. Reading needs a login. Writing needs a Django permission,
which is granted to a user or to a group in the admin:

    accounts.post_entries     open accounts, post entries and transfers, import bank feeds
    accounts.reverse_entries  reverse a posted entry
    accounts.close_periods    create, close and reopen accounting periods

They are separate so that the person who prepares entries need not be the
person who can undo them.
"""

from rest_framework.permissions import SAFE_METHODS, BasePermission

POST_ENTRIES = 'accounts.post_entries'
REVERSE_ENTRIES = 'accounts.reverse_entries'


def read_or(permission):
    """Any authenticated user may read; anything else needs `permission`."""

    class ReadOrPermission(BasePermission):
        def has_permission(self, request, view):
            if not (request.user and request.user.is_authenticated):
                return False
            return request.method in SAFE_METHODS or request.user.has_perm(permission)

    return ReadOrPermission


CLOSE_PERIODS = 'accounts.close_periods'

CanPost = read_or(POST_ENTRIES)
CanClosePeriods = read_or(CLOSE_PERIODS)
CanReverse = read_or(REVERSE_ENTRIES)
