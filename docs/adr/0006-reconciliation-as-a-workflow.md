# 6. Reconciliation as a workflow

- Status: accepted (2026-12-09). Implemented on `modernize/m9-reconciliation`.
- Date: 2026-12-09

## Context

Milestone 3 imported bank lines and matched each to one journal entry automatically: `bank_transaction.matched_entry`, a one-to-one column. That was the simplest thing that worked, and it had five faults that this record answers:

1. The matcher's guess became fact with nobody looking at it.
2. One line could match one entry and nothing else. A deposit of three payments had no match.
3. An entry could be matched from one bank line only, so a transfer between two of an organisation's own bank accounts could be matched on one side and never on the other.
4. A bank line with no entry stayed unmatched; there was no way to act on it.
5. A line the bank sent again with different content was ignored as a duplicate.

## Decision 1: a match is a row of its own, with members

`bank_match` has a status (suggested, confirmed, rejected) and a rule that says where it came from. `bank_match_item` lists its members: bank lines and journal entries. Any number of each, as long as the bank lines' total equals what the entries did to the bank account.

Two partial unique indexes hold the rule that matters, for any writer:

- a bank line is in at most one active match;
- an entry is in at most one active match **per bank account**. That last part is what lets a transfer between two bank accounts be matched once on each side.

An item is active while its match is suggested or confirmed. Rejecting a match deactivates its items and keeps the match.

## Decision 2: the matcher suggests; a person decides

The background task creates suggestions only. Confirming, rejecting and matching by hand need the permission `accounts.reconcile` and record who decided.

Auto-confirming exact matches would save clicks, and for most lines it would be right. It was not done, because the cost of a wrong match is not symmetric: a wrong confirmed match hides a missing or duplicated entry until someone audits the account, while an unconfirmed right one costs a click. A threshold for auto-confirmation is a product decision that needs data this repository does not have.

A rejected suggestion is remembered by a signature of its members, and the matcher does not offer the same set again. It moves on to the next candidate.

## Decision 3: what the matcher tries, and what it does not

For each unmatched bank line, among entries that moved money on that account in the same direction within three days and are in no active match:

1. one entry for exactly the amount;
2. otherwise two or three entries that add up to it, drawn from at most twelve candidates (286 combinations).

It does not try several bank lines against one entry, amounts that differ by a fee, or text similarity. A person can make any of those matches by hand, since a manual match only has to add up.

The limit on candidates is what keeps the subset search bounded. An account with hundreds of same-day entries would need a different method.

## Decision 4: a correction from the bank changes the bank line, never the journal

When a feed contains a stored id with different content, the stored line takes the new content, the old content is kept in `bank_transaction_revision`, and the line is marked corrected. If the amount changed and the line was in a match, the match is rejected with a note, because it no longer adds up. The line returns to the unmatched list.

Nothing is posted and nothing in the journal changes, even when the original entry is in an open period. What the correction means for the books is a person's decision: reverse and repost, or post the difference. If the entry is in a closed period, the adjustment goes in an open one.

## Decision 5: an id for a line that has none

A feed without ids gets one per line: a hash of the date, the amount, the description, and the position of the line among identical lines of the same file. Two identical card payments on one day are two lines, and the same file sent again produces the same ids.

This is weaker than a real id and the stored line says so (`generated_id`). It holds while the bank resends whole days. A partial resend shifts the positions and can duplicate or miss a line. A line with a generated id cannot be recognised as corrected, since its content is its id.

## Decision 6: posting from a bank line

`POST /accounts/<id>/bank-transactions/<line>/post` with the account for the other side posts the entry the line calls for, dated as the bank dated it, and records a confirmed match between the two, in one transaction. It needs `post_entries`, goes through the ledger like any entry, and is refused if the date is in a closed period unless another date is given.

## Decision 7: a task that fails is retried, then written down

The matching task retries on a database error, up to five times with exponential backoff and jitter. When it gives up, or fails for any other reason, a row goes into `failed_task` with its name, arguments and error. `manage.py retry_failed_tasks` sends those again. The admin lists them.

The dead-letter list is in the same database as everything else. If the task failed because the database is unreachable, recording the failure fails too, and only the worker's log has it.

## Consequences

- `bank_transaction.matched_entry` is gone, removed in three migrations: create the match tables, convert each matched line into a confirmed match, drop the column. The conversion is reversible for matches of one line and one entry.
- A bank line's state (unmatched, suggested, confirmed) is derived from its active match, not stored on the line.
- The matcher runs when a feed is imported. An entry posted after the import is not noticed until the next import or until someone calls `suggest-matches`.
- All changes to an account's matches take one advisory lock per bank account. Reconciling one account does not block another.
