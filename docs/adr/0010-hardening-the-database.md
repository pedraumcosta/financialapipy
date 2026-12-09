# 10. Hardening the database

- Status: accepted (2026-12-09). Implemented on `modernize/m12-hardening`.
- Date: 2026-12-09

## Context

Earlier milestones put the ledger's rules in the database and each listed what that did not cover: the application connected as the owner of its tables, one equity row was locked by every account opened, no account could be overdrawn at all, and several migrations would block a table that was large and in use. This record is about those four.

## Decision 1: the application connects as a role that owns nothing

Triggers keep the journal append-only against `UPDATE` and `DELETE`. They do nothing against `TRUNCATE`, against `ALTER TABLE ... DISABLE TRIGGER`, or against dropping the trigger. Those are privileges of the table's owner, and until now the owner was the application.

`manage.py setup_app_role <role>` gives a second role what the application needs at run time: `SELECT`, `INSERT`, `UPDATE` and `DELETE` on tables, and use of the sequences. Not `TRUNCATE`. On the append-only tables not `UPDATE` or `DELETE` either, so those statements fail on privilege before they reach the trigger. The role owns nothing, and in PostgreSQL only an owner can alter a table, disable or drop its triggers, or drop it.

Migrations run as the owner; the web and worker processes run as the role. The command is run after every migrate, starts by revoking everything, and is therefore also how a privilege is taken away. The Compose profile does exactly this.

A test connects as such a role and tries eleven statements, from `TRUNCATE journal_line` to `DROP FUNCTION journal_is_append_only() CASCADE`. Each is refused for lack of privilege. The same role can post an entry, and an unbalanced one still fails at commit: the triggers apply to it like anyone.

What is not covered: the owner's password still exists, and whoever holds it can do anything. That is a question of who can deploy.

## Decision 2: an account can keep no balance on its row

Decision record 2 kept the balance on the account row because a posting must lock the row anyway to refuse an overdraft, and said this would be wrong for an account on one side of most entries. One such account existed from the start: the opening-balance equity account, locked by every account opened in its currency.

An account can now be marked `balance_derived`. Its balance is the sum of its lines whenever it is asked for; the column stays at zero; a posting neither locks the row nor writes to it. The opening-balance accounts are marked so, and existing ones were converted by a migration.

The price is stated in the model: with no row lock and no cached number there is nothing to refuse an overdraft against, so the option is not offered for assets and liabilities, where an overdraft is the thing to prevent. It suits revenue, expense and equity accounts with heavy traffic.

Cost to the common case: none. The ledger asks for the accounts that do keep a balance, under a lock, in one query, as before. Only if that returns fewer rows than were asked for does a second query fetch the ones that keep none.

What was measured and what was not: a test holds one account opening open and checks that a second completes within a 300 ms lock timeout, which it could not before. A throughput benchmark (eight threads opening accounts) gave 223, 225 and 318 accounts a second across old and new code on a machine busy with other work. That is noise, and no speed-up is claimed from it.

The receivable and payable control accounts are still locked by every invoice and payment of their entity. They could be marked the same way; they are left as they are until something measures the need.

## Decision 3: an overdraft limit per account

`overdraft_limit_minor` says how far below zero an account may go; zero by default. The ledger refuses a posting that would pass it, and a `CHECK` constraint holds `balance >= -limit` for any writer. Lowering the limit below what is already overdrawn is refused.

## Decision 4: migrations on tables in use, from here on

Section 9 of the modernization notes lists the migrations that would block a large table and what each would have to be. They are not rewritten. They are applied wherever this code runs, and editing an applied migration is a risk of its own. What changes is what comes after:

- `AddConstraintNotValid` adds a `CHECK` in two statements, `NOT VALID` then `VALIDATE`, so the scan runs without blocking reads or writes. It refuses to run inside a transaction, where the first statement's lock would be held through the second.
- `manage.py check_migrations`, in CI, fails on any migration after the baseline that adds an index or a constraint to a table it did not create, unless it uses that operation or `AddIndexConcurrently`, and on any that uses them while atomic.
- The migration of this milestone that replaces the balance constraint on accounts is written that way, and adds the new constraint before dropping the old one, so the rule is never absent.

A test asserts that after migrating a fresh database no constraint is left unvalidated and no index invalid.

## Decision 5: no index for the amount filter

Section 8 said the amount filter "alone on a large journal scans". Measured on 300,000 entries it does not: the planner walks entries newest first, joins their lines and stops at a page. The worst case found was 17 ms, for an amount only 300 entries have. Partial indexes on the two amount columns brought that case to 6 ms and changed nothing else. They would be maintained on every insert into the busiest table. They were not added.

## Consequences

- Deployments need two database credentials, one for migrating and one for running.
- A balance that is not on the row costs a query to read. The account list reads all of them in one.
- Search gained two filters, by account name or code and by the description of a matched bank line. Each is its own parameter, so a search on the memo alone still uses its index. There is still no ranking: the list is paged by cursor on the id, and a relevance order would need a different way of paging.
