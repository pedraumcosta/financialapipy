"""
Backfill: step 2 of 3 in replacing bank_transaction.matched_entry with match
rows. Step 1 (0018) created the match tables; step 3 (0020) drops the column.

Each bank line that was matched to an entry becomes a confirmed match of
one line and one entry. Those matches were made by the automatic matcher of
milestone 3 and were treated as final at the time, so they stay final.
"""

import hashlib

from django.db import migrations
from django.utils import timezone


def signature(bank_transaction_ids, entry_ids):
    # The same function as accounts.bank.signature, frozen here: a migration
    # must not change meaning when application code changes.
    text = 'b:' + ','.join(map(str, sorted(bank_transaction_ids))) + '|e:' + ','.join(map(str, sorted(entry_ids)))
    return hashlib.sha256(text.encode()).hexdigest()


def matched_entries_to_matches(apps, schema_editor):
    BankTransaction = apps.get_model('accounts', 'BankTransaction')
    BankMatch = apps.get_model('accounts', 'BankMatch')
    BankMatchItem = apps.get_model('accounts', 'BankMatchItem')
    db = schema_editor.connection.alias
    now = timezone.now()
    for line in BankTransaction.objects.using(db).filter(matched_entry__isnull=False).iterator():
        match = BankMatch.objects.using(db).create(
            bank_account_id=line.bank_account_id,
            status='confirmed',
            rule='exact',
            signature=signature([line.pk], [line.matched_entry_id]),
            note='Matched automatically before matches needed confirmation.',
            decided_at=now,
        )
        BankMatchItem.objects.using(db).bulk_create(
            [
                BankMatchItem(match=match, bank_account_id=line.bank_account_id, bank_transaction=line),
                BankMatchItem(match=match, bank_account_id=line.bank_account_id, entry_id=line.matched_entry_id),
            ]
        )


def matches_to_matched_entries(apps, schema_editor):
    # The old column holds one entry per line. A confirmed match of exactly
    # one line and one entry goes back; anything richer cannot, and is dropped
    # with the tables when 0018 is undone.
    BankMatch = apps.get_model('accounts', 'BankMatch')
    BankTransaction = apps.get_model('accounts', 'BankTransaction')
    db = schema_editor.connection.alias
    taken = set()
    for match in BankMatch.objects.using(db).filter(status='confirmed').order_by('pk'):
        items = list(match.items.all())
        lines = [item.bank_transaction_id for item in items if item.bank_transaction_id]
        entries = [item.entry_id for item in items if item.entry_id]
        if len(lines) == 1 and len(entries) == 1 and entries[0] not in taken:
            taken.add(entries[0])
            BankTransaction.objects.using(db).filter(pk=lines[0]).update(matched_entry_id=entries[0])


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0018_bank_matches_and_failed_tasks'),
    ]

    operations = [
        migrations.RunPython(matched_entries_to_matches, matches_to_matched_entries),
    ]
