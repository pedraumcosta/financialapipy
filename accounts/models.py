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
