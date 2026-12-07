from django.core.validators import MinValueValidator
from django.db import models


class AccountManager(models.Manager):

    def find_by_name(self, name):
        return self.filter(name=name)


class Account(models.Model):
    """
    Account Model
    Defines the attributes of an account
    """
    name = models.CharField(max_length=255)
    balance = models.FloatField(default=0, validators=[MinValueValidator(0)])
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = AccountManager()
