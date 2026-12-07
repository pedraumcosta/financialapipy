# 1. Money as integer minor units plus a currency code

- Status: proposed. Implemented on `modernize/m1`; to be confirmed or changed by the owner on review.
- Date: 2026-12-04

## Context

The 2021 prototype stored an account balance as a `FloatField` (`accounts/models.py:31` at tag `v2021-prototype`). The transfer endpoint took the amount as an integer number of cents in the URL and divided it by 100 in floating point (`accounts/usecases.py:31-38`). An account had no currency.

A binary float cannot represent most decimal fractions. Run against the 2021 transfer code, an account holding 0.30 that sends 0.10 ends with a stored balance of 0.19999999999999998. The funds check, every comparison and every sum over such values is approximate, and the error grows with each operation.

What the code has to do with money in this milestone and the next one (a double-entry ledger) is add, subtract, compare and sum, and the ledger needs the lines of an entry to sum to exactly zero. Nothing multiplies an amount by a rate yet.

## Decision

Store every amount as an integer count of the currency's minor unit, next to a three-letter ISO 4217 currency code.

- `Account.balance_minor` and `Transfer.amount_minor` are `BigIntegerField`. `Account.currency` and `Transfer.currency` are three-letter codes; accounts default to `USD`.
- A money field is always named `*_minor`, so the unit is visible wherever the value is used.
- The API carries the same representation: `balance_minor` and `amount_minor` are JSON integers. No float and no decimal string crosses the API.
- Amounts are only combined within one currency. A transfer between accounts in different currencies is refused.
- The code never converts between minor and major units. There is therefore no table of currency exponents yet (see Consequences).

The one conversion that does exist is the backfill of the 2021 float balances (migration `0005`). It assumes two decimal places, because the 2021 API counted in cents, labels the rows `USD`, and rounds to the nearest minor unit with ties going to the even neighbour. A legacy balance should already be a whole number of cents, so the rounding mode only decides what happens to values that were never valid; half-even is used because it does not push the total in one direction.

## Alternative considered: `NUMERIC` / `DecimalField`

`DecimalField(max_digits=19, decimal_places=4)` maps to PostgreSQL `NUMERIC(19, 4)` and Python `Decimal`. It is also exact, and it is a common choice in accounting software. It would be the better choice if any of these were true:

- **Values smaller than a minor unit are stored.** Unit prices (0.0035 per call), FX rates, tax rates and accrued interest need more precision than the minor unit. With integers they need either a finer integer scale everywhere or a separate decimal column for the rate and an explicit rounding step that produces minor units. If such values become central to the model, one decimal type for everything is simpler than two representations.
- **Amounts are multiplied and divided often.** Allocation, proration and tax are easier to write and review in `Decimal` with an explicit quantize than as integer arithmetic with hand-written remainder handling.
- **Reports are written directly in SQL.** A `NUMERIC` column reads in major units. A `bigint` column must be divided by ten to the power of the currency's exponent before anyone can read it.
- **Counterparties exchange decimal strings.** Then decimals in and out avoid a conversion at every boundary.

Currencies with different exponents (JPY has 0 decimal places, USD 2, BHD and KWD 3) do not decide between the two. Either way a per-currency exponent is needed: integers need it to know whether `1050` is 10.50 USD or 1,050 JPY, and a fixed-scale `NUMERIC` needs it to stop 10.505 USD from being stored.

Integers were chosen for now because:

- Addition, subtraction and comparison of integers cannot round, so the core needs no rounding policy and has no arithmetic context to get wrong (`Decimal` results depend on the context's precision and rounding mode).
- A JSON integer survives every parser. A decimal has to travel as a string, and a client that turns it into a float brings the original bug back.
- The non-negative balance constraint and the future "entry lines sum to zero" check are plain integer comparisons.
- It is the convention of payment APIs such as Stripe, which take amounts in the smallest currency unit.

## Consequences

- Rounding moves to the edges. Wherever a rate or price turns into an amount, that code must round explicitly and say which mode it uses. Nothing in milestone 1 does this except the backfill.
- A table of currency exponents is required as soon as an amount is shown to a person, parsed from major units, or a currency whose exponent is not 2 is used for anything beyond storage. It is not built yet because nothing would use it.
- Rates, unit prices and percentages, when they arrive, are `DecimalField` columns of their own; they are never minor units.
- `bigint` holds up to 9,223,372,036,854,775,807 minor units. JavaScript clients read JSON numbers as doubles and are exact only up to 9,007,199,254,740,991, about 90 trillion USD in cents.
- Ad-hoc SQL and reports must apply the exponent to display amounts.

## Where the representation is visible

Changing this decision means touching these places and no others:

- `accounts/models.py`: `Account.balance_minor`, `Transfer.amount_minor` and their check constraints, plus a migration. Converting `bigint` minor units to `NUMERIC` is lossless.
- `accounts/serializers.py`: the `balance_minor` and `amount_minor` fields.
- `accounts/usecases.py`: `transfer()` takes `amount_minor`. Its arithmetic (`<`, `-=`, `+=`) is the same for `Decimal`; only the "positive integer" check on the amount is specific to integers.
- The API contract in `README.md` and the tests that assert on `*_minor` values.
