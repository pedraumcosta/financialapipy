"""
The opening-balance equity accounts stop keeping a balance on their row.

Each is one side of every opening balance in its currency, so with the
balance on the row every account opened had to wait for the one before.
From here on their balance is the sum of their lines, and the column is zero.
"""

from django.db import migrations
from django.db.models import F, Sum


def stop_caching(apps, schema_editor):
    Account = apps.get_model('accounts', 'Account')
    opening = Account.objects.using(schema_editor.connection.alias).filter(code__startswith='OPENING-')
    opening.update(balance_derived=True, balance_minor=0)


def cache_again(apps, schema_editor):
    Account = apps.get_model('accounts', 'Account')
    JournalLine = apps.get_model('accounts', 'JournalLine')
    db = schema_editor.connection.alias
    for account in Account.objects.using(db).filter(code__startswith='OPENING-'):
        totals = JournalLine.objects.using(db).filter(account=account).aggregate(
            net_credit=Sum(F('credit_minor') - F('debit_minor'))
        )
        # Equity: credits less debits.
        account.balance_minor = totals['net_credit'] or 0
        account.balance_derived = False
        account.save(update_fields=['balance_minor', 'balance_derived'])


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0026_account_balance_derived'),
    ]

    operations = [
        migrations.RunPython(stop_caching, cache_again),
    ]
