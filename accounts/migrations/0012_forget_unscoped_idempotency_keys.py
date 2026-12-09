"""
Idempotency keys become per-user in 0013. The keys stored so far have no
user, and none can be invented for them, so they are forgotten.

The cost: a request that was first sent before this deploy and is repeated
after it runs a second time. The keys are a 48-hour cache, not a record, and
before this milestone the API had no users at all.
"""

from django.db import migrations


def forget_keys(apps, schema_editor):
    IdempotencyKey = apps.get_model('accounts', 'IdempotencyKey')
    IdempotencyKey.objects.using(schema_editor.connection.alias).all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0011_idempotency_and_bank_feed'),
    ]

    operations = [
        # Going backwards the user column is dropped and the keys can stay.
        migrations.RunPython(forget_keys, migrations.RunPython.noop),
    ]
