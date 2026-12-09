"""
Who may post to which account.

An account is open to every user who may post, unless it is marked
restricted. Then only the users listed for it may post lines to it. The
check sits in the ledger, so it covers every way of posting: an entry, a
transfer, an approval, a reversal.
"""

from django.contrib.auth import get_user_model
from django.db import transaction

from accounts.errors import AccountForbidden, AccountNotFound
from accounts.models import Account, AccountAccess


def refuse_forbidden_accounts(user, accounts):
    """
    Raise if `user` may not post to one of `accounts`. No user means the
    system itself is posting (a migration, a period close), which may.
    """
    if user is None or user.is_superuser:
        return
    restricted = [account.pk for account in accounts if account.restricted]
    if not restricted:
        return
    allowed = set(
        AccountAccess.objects.filter(user=user, account_id__in=restricted).values_list('account_id', flat=True)
    )
    forbidden = sorted(set(restricted) - allowed)
    if forbidden:
        raise AccountForbidden(f'You may not post to account {forbidden[0]}.')


def get_access(account_id):
    try:
        account = Account.objects.get(pk=account_id)
    except Account.DoesNotExist:
        raise AccountNotFound(account_id)
    users = sorted(account.access.values_list('user_id', flat=True))
    return {'restricted': account.restricted, 'users': users}


def set_access(account_id, restricted, user_ids):
    """Replace who may post to the account."""
    with transaction.atomic():
        try:
            account = Account.objects.select_for_update().get(pk=account_id)
        except Account.DoesNotExist:
            raise AccountNotFound(account_id)
        users = get_user_model().objects.filter(pk__in=set(user_ids))
        account.restricted = restricted
        account.save(update_fields=['restricted', 'updated_at'])
        account.access.all().delete()
        AccountAccess.objects.bulk_create(AccountAccess(account=account, user=user) for user in users)
    return get_access(account_id)
