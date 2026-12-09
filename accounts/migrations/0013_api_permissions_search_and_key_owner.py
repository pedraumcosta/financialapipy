import django.contrib.postgres.indexes
import django.db.models.deletion
import django.db.models.functions.text
from django.conf import settings
from django.contrib.postgres.operations import TrigramExtension
from django.db import migrations, models


def forget_keys(apps, schema_editor):
    # Only when migrating backwards: two users may hold the same key, which
    # the old unique constraint on the key alone would refuse.
    IdempotencyKey = apps.get_model('accounts', 'IdempotencyKey')
    IdempotencyKey.objects.using(schema_editor.connection.alias).all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0012_forget_unscoped_idempotency_keys'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(migrations.RunPython.noop, forget_keys),
        migrations.AlterModelOptions(
            name='journalentry',
            options={'permissions': [
                ('post_entries', 'Can open accounts, post entries and transfers, and import bank feeds'),
                ('reverse_entries', 'Can reverse a posted entry'),
            ]},
        ),
        # The table is empty (0012), so the column needs no default.
        migrations.AddField(
            model_name='idempotencykey',
            name='user',
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE, related_name='+', to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name='idempotencykey',
            name='key',
            field=models.CharField(max_length=255),
        ),
        migrations.AddConstraint(
            model_name='idempotencykey',
            constraint=models.UniqueConstraint(fields=('user', 'key'), name='idempotency_key_unique_per_user'),
        ),
        # pg_trgm ships with PostgreSQL and is a trusted extension since
        # version 13: the owner of the database can create it.
        TrigramExtension(),
        migrations.AddIndex(
            model_name='journalentry',
            index=django.contrib.postgres.indexes.GinIndex(
                django.contrib.postgres.indexes.OpClass(
                    django.db.models.functions.text.Upper('memo'), name='gin_trgm_ops',
                ),
                name='journal_entry_memo_trgm',
            ),
        ),
        migrations.AddIndex(
            model_name='journalentry',
            index=models.Index(fields=['entry_date'], name='journal_entry_date'),
        ),
    ]
