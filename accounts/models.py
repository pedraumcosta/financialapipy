from django.core.validators import MinValueValidator, RegexValidator
from django.db import models

validate_currency_code = RegexValidator(
    r'^[A-Z]{3}\Z', 'Enter a three-letter currency code, such as USD.'
)


class AccountManager(models.Manager):

    def find_by_name(self, name):
        return self.filter(name=name)


class Account(models.Model):
    """
    Account Model
    Defines the attributes of an account
    """
    name = models.CharField(max_length=255)
    balance_minor = models.BigIntegerField(default=0, validators=[MinValueValidator(0)])
    currency = models.CharField(max_length=3, default='USD', validators=[validate_currency_code])
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = AccountManager()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(balance_minor__gte=0),
                name='account_balance_minor_non_negative',
            ),
        ]


class Transfer(models.Model):
    """
    The record of one transfer: who paid whom, how much and when.
    """
    from_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='outgoing_transfers')
    to_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='incoming_transfers')
    amount_minor = models.BigIntegerField()
    currency = models.CharField(max_length=3)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount_minor__gt=0),
                name='transfer_amount_minor_positive',
            ),
            models.CheckConstraint(
                condition=~models.Q(from_account=models.F('to_account')),
                name='transfer_accounts_differ',
            ),
        ]
