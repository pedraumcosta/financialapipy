"""
What the database holds about closed periods and closed accounts.

1. No entry is dated inside a closed period. The trigger takes a shared
   advisory lock that every posting holds until it commits. Anything that
   changes a period takes the same lock exclusively (the second trigger), so
   a close waits for the postings in flight and a posting never reads a
   period that is being closed. Without the lock, under READ COMMITTED, a
   posting that checked the period a moment before the close committed
   would land inside the closed period.
2. No line is added to a closed account. The trigger reads the account
   FOR SHARE, so closing the account waits for it and it waits for a close.

lock_timeout applies to advisory locks too: a posting that waits too long
for a close is cancelled like any other statement.
"""

from django.db import migrations

CREATE = """
CREATE FUNCTION journal_entry_in_open_period() RETURNS trigger AS $$
BEGIN
    PERFORM pg_advisory_xact_lock_shared(hashtextextended('accounting-periods', 0));
    IF EXISTS (
        SELECT 1 FROM accounting_period
        WHERE closed_at IS NOT NULL AND NEW.entry_date BETWEEN start_date AND end_date
    ) THEN
        RAISE EXCEPTION 'the accounting period that contains % is closed', NEW.entry_date
            USING ERRCODE = 'check_violation', CONSTRAINT = 'journal_entry_period_open';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER journal_entry_period_open
    BEFORE INSERT ON journal_entry
    FOR EACH ROW EXECUTE FUNCTION journal_entry_in_open_period();

CREATE FUNCTION accounting_period_change_excludes_postings() RETURNS trigger AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('accounting-periods', 0));
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER accounting_period_change_excludes_postings
    BEFORE INSERT OR UPDATE OR DELETE ON accounting_period
    FOR EACH STATEMENT EXECUTE FUNCTION accounting_period_change_excludes_postings();

CREATE FUNCTION journal_line_on_open_account() RETURNS trigger AS $$
BEGIN
    IF (SELECT closed_at FROM accounts_account WHERE id = NEW.account_id FOR SHARE) IS NOT NULL THEN
        RAISE EXCEPTION 'account % is closed', NEW.account_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'journal_line_account_open';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER journal_line_account_open
    BEFORE INSERT ON journal_line
    FOR EACH ROW EXECUTE FUNCTION journal_line_on_open_account();
"""

DROP = """
DROP TRIGGER journal_line_account_open ON journal_line;
DROP FUNCTION journal_line_on_open_account();
DROP TRIGGER accounting_period_change_excludes_postings ON accounting_period;
DROP FUNCTION accounting_period_change_excludes_postings();
DROP TRIGGER journal_entry_period_open ON journal_entry;
DROP FUNCTION journal_entry_in_open_period();
"""


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0015_periods_and_account_closing'),
    ]

    operations = [
        migrations.RunSQL(CREATE, DROP),
    ]
