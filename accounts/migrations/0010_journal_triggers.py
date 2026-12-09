"""
The ledger rules that the database holds, whatever code writes to it.

1. An entry balances. A CHECK constraint sees one row, and this is a rule
   about all the lines of an entry, so it is a constraint trigger. It is
   deferred: it runs at commit, when the whole entry is there.
2. The journal is append-only. UPDATE and DELETE on both tables are refused.
3. A posted entry is closed. A line can be inserted only by the transaction
   that inserted its entry (journal_entry.posted_txid). txid_current() is the
   id of the top-level transaction, so this also holds inside a savepoint.

Not covered: TRUNCATE, and a role that drops the triggers. Those are a
matter of database privileges, not of triggers.
"""

from django.db import migrations

CREATE = """
CREATE FUNCTION journal_entry_must_balance() RETURNS trigger AS $$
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

CREATE CONSTRAINT TRIGGER journal_entry_balanced
    AFTER INSERT ON journal_line
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION journal_entry_must_balance();

CREATE CONSTRAINT TRIGGER journal_entry_has_lines
    AFTER INSERT ON journal_entry
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION journal_entry_must_balance();

CREATE FUNCTION journal_is_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '% on % is refused: the journal is append-only, post a reversing entry instead',
        TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation', CONSTRAINT = 'journal_append_only';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER journal_entry_append_only
    BEFORE UPDATE OR DELETE ON journal_entry
    FOR EACH ROW EXECUTE FUNCTION journal_is_append_only();

CREATE TRIGGER journal_line_append_only
    BEFORE UPDATE OR DELETE ON journal_line
    FOR EACH ROW EXECUTE FUNCTION journal_is_append_only();

CREATE FUNCTION journal_line_joins_an_open_entry() RETURNS trigger AS $$
BEGIN
    IF (SELECT posted_txid FROM journal_entry WHERE id = NEW.entry_id)
            IS DISTINCT FROM txid_current() THEN
        RAISE EXCEPTION 'journal entry % is posted: lines cannot be added to it', NEW.entry_id
            USING ERRCODE = 'restrict_violation', CONSTRAINT = 'journal_entry_closed';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER journal_entry_closed
    BEFORE INSERT ON journal_line
    FOR EACH ROW EXECUTE FUNCTION journal_line_joins_an_open_entry();
"""

DROP = """
DROP TRIGGER journal_entry_closed ON journal_line;
DROP FUNCTION journal_line_joins_an_open_entry();
DROP TRIGGER journal_line_append_only ON journal_line;
DROP TRIGGER journal_entry_append_only ON journal_entry;
DROP FUNCTION journal_is_append_only();
DROP TRIGGER journal_entry_has_lines ON journal_entry;
DROP TRIGGER journal_entry_balanced ON journal_line;
DROP FUNCTION journal_entry_must_balance();
"""


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0009_opening_balances'),
    ]

    operations = [
        migrations.RunSQL(CREATE, DROP),
    ]
