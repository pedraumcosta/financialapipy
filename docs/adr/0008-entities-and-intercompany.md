# 8. Entities and intercompany entries

- Status: accepted (2026-12-09). Implemented on `modernize/m11a-entities`.
- Date: 2026-12-09

## Context

There was one set of books. A group of companies keeps one per company, reports each on its own, and reports the group as a whole with the dealings between its members removed. This record covers the first half: several sets of books and money moving between them. Currencies, translation and the consolidated report are the next milestone.

## Decision 1: an entity is a column on the account, not a database or a schema

`entity` has a code, a name, a base currency and an optional parent. Every account belongs to one entity. Nothing else carries an entity directly except documents; a journal line's entity is its account's.

The alternatives were a schema or a database per entity. Either gives isolation for free and makes the one thing a group needs, a single entry that touches two of its companies and a single query across all of them, hard or impossible. A column keeps both.

The first entity, `MAIN`, is created on demand, and an account that names no entity joins it. The repository still works with no setup, and every account that existed before this milestone is in `MAIN`.

## Decision 2: an entry balances within each entity it touches

Before, debits had to equal credits per currency. Now they must be equal per currency **within each entity**. The service checks it, and the database trigger of milestone 2 was replaced by one that groups by the account's entity.

Without this rule an entry could debit one company's bank account and credit another's, balance overall, and leave each company's books out by the amount. A test writes exactly that entry directly to the tables and the commit is refused.

## Decision 3: money between entities goes through mirror accounts

`intercompany_transfer` posts one entry with four lines. The paying entity credits its bank and debits an intercompany account; the receiving entity debits its bank and credits its own intercompany account. Each entity balances.

Each entity has one intercompany account per counterparty and currency (`IC-<code>-<currency>`), holding what the counterparty owes it, net. The two accounts of a pair always hold opposite amounts: one says +5,000, the other -5,000. They are assets that may go negative, the one exception besides equity to the rule that a balance stays at or above zero; a `CHECK` constraint allows it only for accounts that name a counterparty.

One net account per pair, not a "due from" and a "due to", so that money going back and forth nets in one place and consolidation has one balance to remove per pair.

An ordinary transfer between accounts of two entities is refused with `different_entities`. It is a separate operation with its own permission, `accounts.manage_entities`, because it creates a debt between companies.

## Decision 4: what else became per entity

- **Account codes** are unique within an entity, so two companies can share a chart of accounts. A duplicate is reported by the use case (409 `account_code_taken`), since the constraint now spans two columns.
- **System accounts**: opening balances, retained earnings and the receivable and payable control accounts exist per entity.
- **Invoice numbers**: each entity has its own gapless sequence.
- **Documents**: an invoice's lines belong to one entity, and its payment goes through a bank account of that entity.
- **The trial balance** totals per entity and currency and can be asked for one entity.

Left global on purpose: parties (one customer can buy from two of the group's companies), users and permissions, and accounting periods (a close locks the date range for every entity).

## Consequences

- Permissions do not know about entities. A user who may post may post in every entity, unless accounts are restricted one by one (milestone 8).
- Periods are shared. Entities with different fiscal calendars are not supported.
- An intercompany transfer needs both accounts in the same currency.
- Nothing settles an intercompany balance except another transfer.
