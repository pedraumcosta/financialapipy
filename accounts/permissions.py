"""
Who may do what. Reading needs a login. Writing needs a Django permission,
which is granted to a user or to a group in the admin:

    accounts.post_entries     open accounts, post entries and transfers, import bank feeds
    accounts.reverse_entries  reverse a posted entry
    accounts.close_periods    create, close and reopen accounting periods
    accounts.prepare_entries  prepare draft entries, which post nothing
    accounts.approve_entries  approve or reject drafts prepared by someone else
    accounts.manage_account_access  restrict an account and choose who may post to it
    accounts.reconcile        confirm, reject and create matches between bank lines and entries
    accounts.manage_entities  create entities and move money between them

accounts.post_entries posts without an approval. Where every entry must be
approved, grant prepare_entries and approve_entries and leave it out.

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
PREPARE_ENTRIES = 'accounts.prepare_entries'
APPROVE_ENTRIES = 'accounts.approve_entries'
MANAGE_ACCOUNT_ACCESS = 'accounts.manage_account_access'
RECONCILE = 'accounts.reconcile'
MANAGE_ENTITIES = 'accounts.manage_entities'

CanPost = read_or(POST_ENTRIES)
CanClosePeriods = read_or(CLOSE_PERIODS)
CanPrepare = read_or(PREPARE_ENTRIES)
CanApprove = read_or(APPROVE_ENTRIES)
CanManageAccess = read_or(MANAGE_ACCOUNT_ACCESS)
CanReconcile = read_or(RECONCILE)
CanManageEntities = read_or(MANAGE_ENTITIES)
CanReverse = read_or(REVERSE_ENTRIES)
