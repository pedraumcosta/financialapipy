# 2. Where the ledger's rules live, and what a balance is

- Status: accepted (2026-12-09). Implemented on `modernize/m2-ledger`.
- Date: 2026-12-09

## Context

Until this milestone a balance was a number on the account row, and a transfer changed two of them. Nothing recorded why a balance had its value, an opening balance was money from nowhere, and a `Transfer` row could be edited or deleted without the balances noticing.

A double-entry ledger replaces that with journal entries. An entry is a set of lines, each a debit or a credit on one account, and its debits equal its credits. Three questions had to be settled before writing it.

## Decision 1: debit and credit are two columns

A line has `debit_minor` and `credit_minor`, both non-negative, exactly one above zero (`CHECK` constraints). The alternative is one signed `amount_minor`.

Two columns cost one more integer per row and a constraint. In return a query for a trial balance or for one side of an account is a plain `sum()` with no `CASE`, and a reversal, which swaps the sides, stays distinguishable from a negative original. The table and column names (`journal_entry`, `journal_line`) are set with `db_table`, so the SQL anyone writes against the tables reads as accounting, not as Django.

## Decision 2: the service checks the entry, and the database checks it again

`accounts/ledger.py` is the only code that posts. It refuses an entry that does not balance before writing anything, and it is where the error messages a client sees come from.

The database holds the same rules for every writer, including code that bypasses the service, a migration, or a person in `psql` (migration `0010`):

| Rule | Held by |
|---|---|
| A line is a debit or a credit, not both, not neither | `CHECK` on `journal_line` |
| An entry has at least two lines and its debits equal its credits, per currency | a deferred constraint trigger, run at commit |
| An entry is reversed at most once | the unique constraint of the one-to-one `reverses_id` |
| An entry and its lines are never updated or deleted | a `BEFORE UPDATE OR DELETE` trigger on both tables |
| No line is added to an entry after the transaction that posted it | a `BEFORE INSERT` trigger comparing `journal_entry.posted_txid` with `txid_current()` |

The balance rule cannot be a `CHECK`: a `CHECK` sees one row and this is a rule about a group. The trigger is deferred because while the lines are being inserted the entry is, correctly, unbalanced.

The cost was measured (docs/MODERNIZATION.md, section 6): the triggers add 0.10 ms to a transfer of 2.51 ms, about 4%.

The alternative, service code only, is what most applications do. It holds until a second code path writes to the tables, and in a ledger the cost of that day is a set of books that do not balance, found at the next close.

## Decision 3: the balance on the account is a cache, kept under the row lock

`Account.balance_minor` stays. The truth is the sum of the account's lines; the column is updated by the ledger in the transaction that inserts them.

Deriving the balance on every read would remove the cache and the risk of it drifting. It was kept for two reasons. First, a transfer has to refuse an overdraft, and to do that safely it must stop another posting from changing the balance between the check and the write. That means locking the account row whether the balance is stored on it or not, so the write to the row adds little. Second, the non-negative `CHECK` on the column is the last line of defence against an overdraft, and it needs the column.

The cost is one hot row per busy account: every posting to an account waits for the previous one. That is acceptable for an account whose balance must be checked. It would be wrong for an account that takes one side of most entries, such as a revenue account in a busy system, where balances should be derived or kept in a separate table updated in batches. This repository has one such row, the opening-balance equity account, and it is written only when an account is opened.

The balance is stated on the account's normal side: debits less credits for assets and expenses, credits less debits for liabilities, equity and revenue. Only equity may go below zero.

A cache can drift if something writes the column directly. `manage.py verify_ledger` recomputes every balance from the lines and fails if any differs; a test proves it notices.

## Consequences

- An opening balance is an entry against an equity account, `OPENING-<currency>`. Money no longer appears from nowhere, and the trial balance balances from the first row.
- Balances that existed before the ledger became opening entries in a data migration (`0009`). Transfers made before it have no entries of their own.
- A mistake is corrected by posting a reversal. A reversal that would overdraw an account is refused.
- An account that appears in the journal cannot be deleted. There is still no "closed" state.
- `TRUNCATE` and dropping the triggers are not prevented. That is a matter of which database role the application connects as.
