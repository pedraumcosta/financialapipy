from accounts.models import Account
from django.db import transaction


class AccountNotFoundError(Exception):
    pass


class BusinessException(Exception):
    pass


class TransferBalance:
    def __init__(self, from_account_id, to_account_id, amount):
        self.from_account_id = from_account_id
        self.to_account_id = to_account_id
        self.amount = amount

    def execute(self):
        try:
            from_account = Account.objects.get(pk=self.from_account_id)
            to_account = Account.objects.get(pk=self.to_account_id)
        except Account.DoesNotExist:
            raise AccountNotFoundError('Account not found')

        if from_account.balance_minor - self.amount > 0:
            with transaction.atomic():
                from_account.balance_minor = from_account.balance_minor - self.amount
                to_account.balance_minor = to_account.balance_minor + self.amount
                from_account.save()
                to_account.save()
                return True
        else:
            raise BusinessException("Not enough funds on source account")
