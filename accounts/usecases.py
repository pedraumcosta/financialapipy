from accounts.models import Account, Transfer
from django.db import transaction


class DomainError(Exception):
    """A business rule refused the request. `code` names the rule for API clients."""
    code = 'domain_error'


class AccountNotFound(DomainError):
    code = 'account_not_found'


class InsufficientFunds(DomainError):
    code = 'insufficient_funds'


class InvalidAmount(DomainError):
    code = 'invalid_amount'


class SameAccount(DomainError):
    code = 'same_account'


class CurrencyMismatch(DomainError):
    code = 'currency_mismatch'


def transfer(from_account_id, to_account_id, amount_minor):
    """
    Move amount_minor from one account to another and return the Transfer
    that records it. Either both balances change and the record exists, or
    nothing changes.
    """
    if not isinstance(amount_minor, int) or amount_minor <= 0:
        raise InvalidAmount('amount_minor must be a positive integer.')
    if from_account_id == to_account_id:
        raise SameAccount('from_account and to_account must be different accounts.')

    with transaction.atomic():
        # Both rows are locked until commit, so no other transfer can change a
        # balance between the funds check and the update. They are locked in
        # primary-key order so that two transfers in opposite directions wait
        # for the same first row instead of each holding one and waiting for
        # the other.
        accounts = {}
        for account_id in sorted((from_account_id, to_account_id)):
            try:
                accounts[account_id] = Account.objects.select_for_update().get(pk=account_id)
            except Account.DoesNotExist:
                raise AccountNotFound(f'Account {account_id} does not exist.')
        source = accounts[from_account_id]
        destination = accounts[to_account_id]

        if source.currency != destination.currency:
            raise CurrencyMismatch(
                f'Account {source.pk} is in {source.currency} '
                f'and account {destination.pk} is in {destination.currency}.'
            )
        if source.balance_minor < amount_minor:
            raise InsufficientFunds(f'Account {source.pk} does not hold {amount_minor}.')

        source.balance_minor -= amount_minor
        destination.balance_minor += amount_minor
        source.save(update_fields=['balance_minor', 'updated_at'])
        destination.save(update_fields=['balance_minor', 'updated_at'])
        return Transfer.objects.create(
            from_account=source,
            to_account=destination,
            amount_minor=amount_minor,
            currency=source.currency,
        )
