"""
Turns the balances that exist before the ledger into history.

Each account that holds money gets one entry dated today: a debit to the
account and a credit to the opening-balance equity account of its currency.
After this migration every balance is the sum of the account's lines, which
is what the ledger maintains from here on. Transfers made before the ledger
get no entries of their own; their effect is inside these balances.

It runs before the triggers of 0010 are created, so that reversing the
migrations can delete these rows: 0010 is undone first.
"""

import datetime
from collections import defaultdict

from django.db import migrations

OPENING_CODE_PREFIX = 'OPENING-'


def post_opening_balances(apps, schema_editor):
    Account = apps.get_model('accounts', 'Account')
    JournalEntry = apps.get_model('accounts', 'JournalEntry')
    JournalLine = apps.get_model('accounts', 'JournalLine')
    db = schema_editor.connection.alias
    today = datetime.date.today()

    equity = {}
    totals = defaultdict(int)
    # Every account is an asset here: the type column was added by 0008 with
    # that default.
    for account in Account.objects.using(db).filter(balance_minor__gt=0).order_by('pk'):
        if account.currency not in equity:
            equity[account.currency] = Account.objects.using(db).create(
                code=OPENING_CODE_PREFIX + account.currency,
                name=f'Opening balances ({account.currency})',
                type='equity',
                currency=account.currency,
            )
        entry = JournalEntry.objects.using(db).create(entry_date=today, memo='Opening balance')
        JournalLine.objects.using(db).bulk_create([
            JournalLine(
                entry=entry, account=account, currency=account.currency,
                debit_minor=account.balance_minor,
            ),
            JournalLine(
                entry=entry, account=equity[account.currency], currency=account.currency,
                credit_minor=account.balance_minor,
            ),
        ])
        totals[account.currency] += account.balance_minor

    for currency, account in equity.items():
        account.balance_minor = totals[currency]
        account.save(update_fields=['balance_minor'])


def remove_the_journal(apps, schema_editor):
    # Undoing 0008 drops the journal tables, so nothing in them can be kept.
    # The balances stay as they are on the accounts.
    Account = apps.get_model('accounts', 'Account')
    JournalEntry = apps.get_model('accounts', 'JournalEntry')
    JournalLine = apps.get_model('accounts', 'JournalLine')
    Transfer = apps.get_model('accounts', 'Transfer')
    db = schema_editor.connection.alias

    Transfer.objects.using(db).update(entry=None)
    JournalEntry.objects.using(db).update(reverses=None)
    JournalLine.objects.using(db).all().delete()
    JournalEntry.objects.using(db).all().delete()
    Account.objects.using(db).filter(code__startswith=OPENING_CODE_PREFIX).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0008_ledger'),
    ]

    operations = [
        migrations.RunPython(post_opening_balances, remove_the_journal),
    ]
