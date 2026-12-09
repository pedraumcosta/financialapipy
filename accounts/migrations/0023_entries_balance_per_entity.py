"""
An entry now balances within each entity it touches, per currency.

An entry between two entities that only balanced overall would move value
from one set of books to another with nothing in either to show for it.
The trigger function of 0010 is replaced; the triggers that call it stay.
"""

from django.db import migrations

PER_ENTITY = """
CREATE OR REPLACE FUNCTION journal_entry_must_balance() RETURNS trigger AS $$
DECLARE
    checked_entry_id bigint;
BEGIN
    IF TG_TABLE_NAME = 'journal_entry' THEN
        checked_entry_id := NEW.id;
    ELSE
        checked_entry_id := NEW.entry_id;
    END IF;

    IF (SELECT count(*) FROM journal_line WHERE entry_id = checked_entry_id) < 2 THEN
        RAISE EXCEPTION 'journal entry % has fewer than two lines', checked_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'journal_entry_has_lines';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM journal_line line
        JOIN accounts_account account ON account.id = line.account_id
        WHERE line.entry_id = checked_entry_id
        GROUP BY account.entity_id, line.currency
        HAVING sum(line.debit_minor) <> sum(line.credit_minor)
    ) THEN
        RAISE EXCEPTION 'journal entry % does not balance', checked_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'journal_entry_balanced';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""

PER_CURRENCY = """
CREATE OR REPLACE FUNCTION journal_entry_must_balance() RETURNS trigger AS $$
DECLARE
    checked_entry_id bigint;
BEGIN
    IF TG_TABLE_NAME = 'journal_entry' THEN
        checked_entry_id := NEW.id;
    ELSE
        checked_entry_id := NEW.entry_id;
    END IF;

    IF (SELECT count(*) FROM journal_line WHERE entry_id = checked_entry_id) < 2 THEN
        RAISE EXCEPTION 'journal entry % has fewer than two lines', checked_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'journal_entry_has_lines';
    END IF;

    IF EXISTS (
        SELECT 1 FROM journal_line WHERE entry_id = checked_entry_id
        GROUP BY currency HAVING sum(debit_minor) <> sum(credit_minor)
    ) THEN
        RAISE EXCEPTION 'journal entry % does not balance', checked_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'journal_entry_balanced';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0022_entities'),
    ]

    operations = [
        migrations.RunSQL(PER_ENTITY, PER_CURRENCY),
    ]
