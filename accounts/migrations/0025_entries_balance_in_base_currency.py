"""
An entry now balances within each entity in that entity's base currency.

Until now debits had to equal credits per currency, which made an entry in
two currencies impossible. The books of an entity are kept in one currency,
its base currency, and that is where they must balance: a line's base
amount is its debit_base or credit_base, or, when those are NULL, its
amount in the account's currency (the account is kept in the base currency).
"""

from django.db import migrations

HEAD = """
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
"""

TAIL = """
    ) THEN
        RAISE EXCEPTION 'journal entry % does not balance', checked_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'journal_entry_balanced';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""

IN_BASE_CURRENCY = (
    HEAD
    + """        GROUP BY account.entity_id
        HAVING sum(coalesce(line.debit_base, line.debit_minor)) <> sum(coalesce(line.credit_base, line.credit_minor))"""
    + TAIL
)

PER_CURRENCY = (
    HEAD
    + """        GROUP BY account.entity_id, line.currency
        HAVING sum(line.debit_minor) <> sum(line.credit_minor)"""
    + TAIL
)


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0024_currencies_and_base_amounts'),
    ]

    operations = [
        migrations.RunSQL(IN_BASE_CURRENCY, PER_CURRENCY),
    ]
