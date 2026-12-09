from django.db import transaction
from django.db.models import ProtectedError
from django.utils import timezone

from accounts import ledger
from accounts.errors import (  # noqa: F401  (the errors are part of this module's interface)
    AccountClosed,
    AccountHasHistory,
    AccountNotEmpty,
    AccountNotFound,
    BalanceLimitExceeded,
    Busy,
    CurrencyMismatch,
    DomainError,
    EntryAlreadyReversed,
    EntryNotFound,
    InsufficientFunds,
    InvalidAmount,
    InvalidEntry,
    NotABankAccount,
    NotAnAssetAccount,
    PeriodClosed,
    SameAccount,
    UnbalancedEntry,
)
from accounts.models import Account, AccountType, Transfer


def opening_balance_account(currency):
    """The equity account that is the other side of every opening balance in `currency`."""
    account, _ = Account.objects.get_or_create(
        code=f'OPENING-{currency}',
        defaults={
            'name': f'Opening balances ({currency})',
            'type': AccountType.EQUITY,
            'currency': currency,
        },
    )
    return account


def open_account(name, currency='USD', balance_minor=0, type=AccountType.ASSET, code=None, posted_by=None):
    """
    Create an account. An opening balance is not a number written on the
    account: it is an entry between the account and the opening-balance
    equity account, so it appears in the journal like any other money.
    """
    with transaction.atomic():
        account = Account.objects.create(name=name, currency=currency, type=type, code=code)
        if balance_minor:
            equity = opening_balance_account(currency)
            if account.is_debit_normal:
                lines = [ledger.debit(account.pk, balance_minor), ledger.credit(equity.pk, balance_minor)]
            else:
                lines = [ledger.debit(equity.pk, balance_minor), ledger.credit(account.pk, balance_minor)]
            ledger.post_entry(lines, memo='Opening balance', posted_by=posted_by)
            account.refresh_from_db()
        return account


def transfer(from_account_id, to_account_id, amount_minor, posted_by=None):
    """
    Move amount_minor from one asset account to another and return the
    Transfer that records it. The money moves in one journal entry: a debit
    to the destination and a credit to the source. Either the entry, both
    balances and the record are committed, or nothing is.
    """
    if not ledger.is_amount(amount_minor) or amount_minor == 0:
        raise InvalidAmount('amount_minor must be a positive integer.')
    if from_account_id == to_account_id:
        raise SameAccount('from_account and to_account must be different accounts.')

    with transaction.atomic():
        # Both rows stay locked until commit, so no other posting can change
        # a balance between the funds check and the update.
        accounts = ledger.lock_accounts([from_account_id, to_account_id])
        source = accounts[from_account_id]
        destination = accounts[to_account_id]

        for account in (source, destination):
            if account.type != AccountType.ASSET:
                raise NotAnAssetAccount(f'Account {account.pk} is a {account.type} account.')
        if source.currency != destination.currency:
            raise CurrencyMismatch(
                f'Account {source.pk} is in {source.currency} '
                f'and account {destination.pk} is in {destination.currency}.'
            )

        entry = ledger.post_to_locked_accounts(
            accounts,
            [ledger.debit(destination.pk, amount_minor), ledger.credit(source.pk, amount_minor)],
            memo=f'Transfer from account {source.pk} to account {destination.pk}',
            posted_by=posted_by,
        )
        return Transfer.objects.create(
            from_account=source,
            to_account=destination,
            amount_minor=amount_minor,
            currency=source.currency,
            entry=entry,
        )


def locked_account(account_id):
    try:
        return Account.objects.select_for_update().get(pk=account_id)
    except Account.DoesNotExist:
        raise AccountNotFound(account_id)


def close_account(account_id):
    """
    Retire an account that holds no money. It keeps its history and its
    place in reports, and takes no new lines.
    """
    with transaction.atomic():
        # Locked, as a posting locks it: no line can arrive between the
        # balance check and the close.
        account = locked_account(account_id)
        if account.balance_minor != 0:
            raise AccountNotEmpty(f'Account {account_id} still holds a balance.')
        if not account.closed_at:
            account.closed_at = timezone.now()
            account.save(update_fields=['closed_at', 'updated_at'])
        return account


def reopen_account(account_id):
    with transaction.atomic():
        account = locked_account(account_id)
        account.closed_at = None
        account.save(update_fields=['closed_at', 'updated_at'])
        return account


def delete_account(account_id):
    """
    Delete an account that holds no money and has never been posted to.
    """
    with transaction.atomic():
        # Locked so that an entry cannot post to the account between the
        # balance check and the delete.
        try:
            account = Account.objects.select_for_update().get(pk=account_id)
        except Account.DoesNotExist:
            raise AccountNotFound(account_id)
        if account.balance_minor != 0:
            raise AccountNotEmpty(f'Account {account_id} still holds a balance.')
        try:
            account.delete()
        except ProtectedError:
            raise AccountHasHistory(f'Account {account_id} appears in the journal.')
