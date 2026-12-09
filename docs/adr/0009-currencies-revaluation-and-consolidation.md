# 9. Currencies, revaluation and consolidation

- Status: accepted (2026-12-09). Implemented on `modernize/m11b-currencies`.
- Date: 2026-12-09
- Extends [decision 1](0001-money-as-integer-minor-units.md), which left currency exponents and conversion for later.

## Context

Each account had a currency, and an entry had to balance in each currency separately. That made an entry in two currencies impossible: buying euros with dollars could not be recorded. An entity's books are kept in one currency, and a balance held in another has to be given a value in it. This record is about where that value lives and what keeps it honest.

## Decision 1: a line carries two amounts, and the entry balances in the second

A journal line has the amount in its account's currency (`debit_minor`, `credit_minor`) and the amount in the base currency of the account's entity (`debit_base`, `credit_base`). The first is what the bank holds. The second is what the books balance in.

The rule that an entry balances per currency is gone. An entry now balances **within each entity, in base amounts**. The trigger sums `coalesce(debit_base, debit_minor)`.

The base columns are `NULL` on a line whose account is kept in the base currency, which is nearly every line: there the amount is its own base amount. This was chosen over storing the number twice for one reason beyond space: adding the columns needed no backfill. Existing rows are append-only, and a backfill would have meant switching the append-only trigger off for a migration. With `NULL` meaning "the same", no existing row was touched.

One caveat follows, and it is stated in the migration: a line posted in a foreign currency **before** this milestone has no base amount and so counts at one to one. No real data exists in that state; the first revaluation corrects the balance of any such monetary account.

## Decision 2: who works out the base amount

- The line's account is in the base currency: the amount itself.
- The caller gave base amounts: those. An exchange does this, because the deal fixes the value.
- Otherwise the ledger converts at the rate of the entry's date, half to even.

Converting line by line rounds line by line. An entry that is balanced in euros can be a cent out in dollars. When every line of an entity in one foreign currency was converted by the ledger and they balance in that currency, the difference is put on the largest of them. A test posts 0.33 + 0.34 against 0.67 at 1.0837 and checks the base amounts add up.

A reversal copies the base amounts of the original. It undoes what was recorded, not what it would be worth today.

## Decision 3: rates are dated, direct or inverse, and never guessed

`exchange_rate` holds what one unit of a currency is worth in another from a date on. The rate of a date is the latest one on or before it; a rate stored the other way round is inverted. There is no triangulation through a third currency, and no fallback: an entry that needs a rate that is not there is refused with `rate_not_found`. A wrong rate applied silently is worse than a refusal.

A currency's decimal places come from the `currency` table, then from a built-in list of the ISO 4217 currencies that do not have two, then default to two. Conversion scales by the difference: 1,000 yen at 0.0065 is 650 cents.

## Decision 4: an exchange records the deal; revaluation finds the gain or loss

`exchange` moves one amount out of an account and another amount into an account in a different currency. Both lines get the same base amount (the base-currency side of the deal when there is one), so it balances by construction and records no gain or loss.

Gains and losses are found by `revalue(entity, as_of)`. For each foreign-currency asset and liability it compares what the balance is worth at the rate of the date with what the books carry it at, and posts the difference: a line with a base amount and no amount in the account's currency, against `FX-GAIN` or `FX-LOSS`. The balance in euros does not move; what it is worth in dollars does. Run twice at one rate, the second run posts nothing.

This one mechanism also clears what settlement leaves behind. An invoice of 100.00 euros issued at 1.10 and paid at 1.20 leaves the receivable control account at zero euros and minus 10.00 dollars. Revaluation sees a balance of zero worth zero, carried at minus 10.00, and posts the 10.00 as a gain. A test follows exactly that case.

The simplification: realized and unrealized differences are not told apart. Both go through the same two accounts.

## Decision 5: the year-end close uses carried amounts

The closing entry brings each income account to zero in both columns: its balance in its currency and what the books carry it at. It does not reconvert at the closing rate, because income was recorded at the rates of the days it was earned.

## Decision 6: consolidation is a report, with three steps

`consolidate(entity, as_of, currency)` posts nothing. For the entity and everything below it:

1. **Translate.** Assets and liabilities at the rate of `as_of`. Equity, revenue and expenses at the rate of the day of each entry, by summing each account's base movement per day and converting day by day.
2. **Eliminate.** An intercompany account whose counterparty is inside the group is left out. The two sides of each pair cancel; their sum is reported as `elimination_difference` and is zero when both translate alike.
3. **Balance.** Translating at different rates leaves the total off zero. That amount is reported as the translation adjustment, on its own line, so the report balances and the number is visible, not buried.

An entity consolidated alone keeps its intercompany balances: seen from inside, the debt to the parent is real.

## Consequences

- A draft entry has no base amounts; it is converted when it is approved.
- An intercompany transfer still needs both accounts in one currency.
- Rates are entered by hand or through the API. Nothing fetches them.
- Consolidation reads every line of the group up to the date, grouped by account and day. It is one query, and on a large journal it is a slow one; a real system keeps period balances.
- No minority interests, no elimination of intercompany revenue and expense, no equity-method investments.
