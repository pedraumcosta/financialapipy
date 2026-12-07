"""
Backfill: step 2 of 3 in replacing the float balance with integer minor units.

Converts each 2021 balance, a float in major units with two decimal places,
to an integer count of minor units. It is a migration of its own because a
migration runs in one transaction on PostgreSQL, and the Django documentation
advises against mixing RunPython with schema changes there.
"""

from decimal import ROUND_HALF_EVEN, Decimal

from django.db import migrations

MINOR_UNITS_PER_MAJOR = 100


def to_minor_units(balance):
    # repr() is the shortest decimal that reads back as the same float, so
    # 650.25 converts as 650.25 rather than as its full binary expansion.
    amount = Decimal(repr(balance)) * MINOR_UNITS_PER_MAJOR
    return int(amount.quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


def to_major_units(balance_minor):
    return balance_minor / MINOR_UNITS_PER_MAJOR


def backfill_balance_minor(apps, schema_editor):
    Account = apps.get_model('accounts', 'Account')
    accounts = Account.objects.using(schema_editor.connection.alias)
    for account in accounts.iterator():
        account.balance_minor = to_minor_units(account.balance)
        account.save(update_fields=['balance_minor'])


def restore_float_balance(apps, schema_editor):
    Account = apps.get_model('accounts', 'Account')
    accounts = Account.objects.using(schema_editor.connection.alias)
    for account in accounts.iterator():
        account.balance = to_major_units(account.balance_minor)
        account.save(update_fields=['balance'])


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0004_add_balance_minor_and_currency'),
    ]

    operations = [
        migrations.RunPython(backfill_balance_minor, restore_float_balance),
    ]
