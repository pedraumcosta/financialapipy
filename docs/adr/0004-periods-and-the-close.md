# 4. Accounting periods, and what a close is

- Status: accepted (2026-12-09). Implemented on `modernize/m7-periods`.
- Date: 2026-12-09

## Context

Until this milestone an entry could be posted with any date. A set of books is reported by period, and a report that has been sent to someone must not change afterwards. That needs a way to say "this span of dates is finished".

## Decision 1: a period is a row; dates outside every period are open

`accounting_period` has a name, a first and a last day, and `closed_at`. Two periods cannot share a day: an exclusion constraint on the date range holds that, where a unique constraint could only compare for equality.

An entry dated on a day that belongs to no period is accepted. The stricter rule, "every entry must fall in an open period", is what a production system would want, and it forces someone to create periods before anything can be posted. It was not taken, so that the repository still works with no setup. It is one `IF NOT EXISTS` in the trigger away.

## Decision 2: a closed period refuses entries in the database, and only there

A `BEFORE INSERT` trigger on `journal_entry` refuses a row dated inside a closed period. The service does not check first.

It did, in the first version: the service took a lock, looked up the period and raised a named error, and the trigger then did the same again. Measured, a transfer went from 2.72 ms to 3.29 ms, almost all of it the two extra round trips. With the trigger as the only check, a transfer measures 2.7 to 2.9 ms, within the noise of the baseline. The service catches the trigger's error and raises `PeriodClosed`, so a client still gets a 409 with a code.

This is the opposite choice from the balanced-entry rule (decision record 2), where the service checks first. There the check is free, because the lines are in memory. Here it costs a query.

## Decision 3: a close excludes postings with a shared and exclusive advisory lock

Checking the period is not enough under PostgreSQL's default isolation level. A posting can check, find the period open, and commit a moment after a close committed; the entry is then inside a closed period.

A row lock does not solve it, because the period that matters may not exist yet, and because a posting should not block other postings. An advisory lock in two modes does:

- The trigger that checks the period first takes the lock `accounting-periods` in **shared** mode. Any number of postings hold it at once, each until it commits.
- Anything that inserts, updates or deletes a period takes it in **exclusive** mode, in a statement-level trigger. `close_period` also takes it first, before it posts anything, so that it never holds the shared lock while waiting for the exclusive one, which two closes doing at once would turn into a deadlock.

A close therefore waits until every posting in flight has committed, and postings that start during a close wait for it and then see its result. A test holds a posting open, starts a close, and asserts through `pg_stat_activity` that the close is waiting on an advisory lock.

The cost: a close stops all posting for its duration, which is milliseconds, and a long-running posting transaction delays a close. `lock_timeout` bounds both waits.

## Decision 4: a correction goes in an open period

Nothing reopens a closed period implicitly. A reversal is dated today unless told otherwise, so reversing a November entry in December leaves November as it was reported and shows the correction in December. Asking for a reversal dated inside the closed period is refused like any other entry.

Reopening is explicit, has its own permission (`accounts.close_periods`), and is recorded: `accounting_period_event` keeps each close and each reopening with the user and the time.

## Decision 5: the year-end entry is optional and belongs to the close

`close_period(..., transfer_income=True)` posts one entry, dated the last day of the period, that brings every revenue and expense account to zero as of that day and puts the difference in the equity account `RETAINED-<currency>`. It is posted before the period is marked closed, in the same transaction. Reopening the period reverses that entry inside the period.

It is optional because only the last period of a fiscal year does this; a month-end close only locks.

## Decision 6: an account can be closed, not only deleted

An account with history could be neither deleted nor retired. `closed_at` retires it: the balance must be zero, it stays in every report, and it takes no new lines. A trigger on `journal_line` reads the account `FOR SHARE` and refuses the line, so closing an account and posting to it cannot interleave.

## Consequences

- Posting has one more server-side check per entry and one per line. No extra round trips.
- There is no fiscal calendar: nothing generates periods, nothing says which period ends a year, and nothing requires periods to be closed in order.
- A close does not check that the period reconciles, that every bank line is matched, or that the trial balance was reviewed. It only locks.
