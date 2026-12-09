# Modernization notes

This repository was written in 2021 as a prototype on Django 1.11 and MySQL. That code is kept at the tag `v2021-prototype`, and the history before it is not rewritten. Since December 2026 it is being rebuilt in milestones. Sections 1 to 5 were written for milestone 1 and describe the code as that milestone left it. Each later milestone adds a section of its own.

1. [Defects in the 2021 code](#1-defects-in-the-2021-code)
2. [Milestone map](#2-milestone-map)
3. [Concurrency: measured results](#3-concurrency-measured-results)
4. [Upgrade breaks, Django 1.11 to 5.2](#4-upgrade-breaks-django-111-to-52)
5. [Deliberately missing after milestone 1](#5-deliberately-missing-after-milestone-1)
6. [Milestone 2: the ledger](#6-milestone-2-the-ledger)
7. [Milestone 3: idempotency and the bank feed](#7-milestone-3-idempotency-and-the-bank-feed)
8. [Milestone 4: the API](#8-milestone-4-the-api)
9. [Milestone 5: delivery](#9-milestone-5-delivery)
10. [Closing pass](#10-closing-pass)
11. [Milestone 7: periods and the close](#11-milestone-7-periods-and-the-close)
12. [Milestone 8: approvals](#12-milestone-8-approvals)
13. [Milestone 9: reconciliation](#13-milestone-9-reconciliation)
14. [Milestone 10: receivables and payables](#14-milestone-10-receivables-and-payables)
15. [Milestone 11, part one: entities](#15-milestone-11-part-one-entities)
16. [Milestone 11, part two: currencies](#16-milestone-11-part-two-currencies)
17. [Milestone 12: hardening the database](#17-milestone-12-hardening-the-database)
18. [Milestone 13: operations](#18-milestone-13-operations)
19. [Milestone 14: load and deployment](#19-milestone-14-load-and-deployment)
20. [What remains](#20-what-remains)

## 1. Defects in the 2021 code

Every `file:line` below refers to the tag, so `git show v2021-prototype:accounts/usecases.py` shows the code in question.

Each defect was checked by reading the source. Those marked **reproduced** were also observed by running the code. The first commit on this branch changes only the settings, the URL configuration, the test runner and one migration, so at that commit the 2021 models, serializers, views and use case run unchanged on Django 5.2 and PostgreSQL 16. They were exercised there with a throwaway script, which is not in the repository. Defect 3 is reproduced by a test that is in the repository (section 3).

### Money

**1. Money was a float, in two different units, with no currency.**
- Where: `accounts/models.py:31` and `accounts/migrations/0002_account_balance.py:18` (`FloatField`); `accounts/usecases.py:31`, `:34` and `:38` (`int(self.amount)/100`); `accounts/views.py:45` (`float(request.data.get('balance'))`). Balances went in and out as floats in major units (`accounts/serializers.py:8`) while the transfer amount was an integer number of cents (`accounts/urls.py:17`, `README.md:42`).
- Why it matters: a binary float cannot hold most decimal fractions, so balances drift and comparisons on them are approximate. **Reproduced:** an account holding 0.30 that transfers 0.10 is stored as 0.19999999999999998. An amount without a currency cannot be added to another safely.
- Replaced by: `Account.balance_minor`, a `BigIntegerField` of minor units, and `Account.currency`. The API uses the same integers. The change is three migrations: `0004` adds the columns, `0005` converts the existing floats with `Decimal` and explicit rounding and can be reversed, `0006` adds the constraint and drops the float. The decision and its alternative are in [adr/0001-money-as-integer-minor-units.md](adr/0001-money-as-integer-minor-units.md).
- Milestone: M1.

**2. A negative balance was refused only by the serializer.**
- Where: `accounts/models.py:31`. `MinValueValidator(0)` runs when a serializer or a form validates input, not when the ORM writes a row.
- Why it matters: any other writer could store one. **Reproduced:** `Account.objects.create(balance=-5.0)` succeeds.
- Replaced by: the check constraint `account_balance_minor_non_negative`. A test shows the database refusing a direct `update()`.
- Milestone: M1.

### Transfer

**3. Check-then-act race: concurrent transfers created money or were lost.**
- Where: `accounts/usecases.py:26-27` read both accounts with no lock and outside any transaction; `:31` checks the funds on those copies; `:32` opens `transaction.atomic()` around the writes only; `:41` and `:43` save each whole row from the copy read at the start (`:50-59`).
- Why it matters: two requests can both pass the check on the same balance, and the later write overwrites the earlier one. **Reproduced** with a port of the algorithm: two transfers of 600 from a balance of 1,000 both succeed and the total goes from 1,000 to 1,600. Numbers are in section 3.
- Replaced by: `accounts.usecases.transfer()`. One transaction covers everything. Both account rows are locked with `select_for_update()` before they are read, in primary-key order, and the checks run on the locked rows. Only the balance column is written back.
- Milestone: M1.

**4. The funds check was `> 0`, so an account could not send its whole balance.**
- Where: `accounts/usecases.py:31`.
- Why it matters: **reproduced:** transferring 100.00 from an account holding 100.00 raises "Not enough funds". An account could never be emptied.
- Replaced by: a transfer is refused only when the balance is less than the amount.
- Milestone: M1.

**5. A transfer left no record.**
- Where: `accounts/usecases.py:33-43`. Two balances are overwritten and nothing else is written.
- Why it matters: nothing can explain afterwards why a balance has its value, so there is no audit trail, no reconciliation and nothing to reverse.
- Replaced by: a `Transfer` row (both accounts, amount, currency, time) written in the same transaction as the two balance updates. Its foreign keys are `PROTECT`, and the database checks that the amount is positive and that the two accounts differ.
- Milestone: M1 for the record. It is a log of transfers and not a ledger; the double-entry ledger is M2.

**6. A transfer from an account to itself created money.**
- Where: `accounts/usecases.py:26-43`. `from_account` and `to_account` are two copies of the same row; the second save, balance plus amount, overwrites the first.
- Why it matters: **reproduced:** an account holding 100.00 that transfers 25.00 to itself ends with 125.00.
- Replaced by: `transfer()` refuses it (`same_account`, HTTP 422), and the constraint `transfer_accounts_differ` backs that up.
- Milestone: M1.

**7. A transfer of zero was accepted.**
- Where: `accounts/urls.py:17`. The pattern `[0-9]+` admits `0`, and nothing checks the amount afterwards.
- Why it matters: **reproduced:** the request answers 201 and does nothing.
- Replaced by: `transfer()` refuses any amount that is not a positive integer (`invalid_amount`, HTTP 422), and the constraint `transfer_amount_minor_positive` backs that up.
- Milestone: M1.

**8. The transfer was a state-changing `GET`.**
- Where: `accounts/urls.py:16-20`, `accounts/views.py:54-60`.
- Why it matters: `GET` is defined as safe. Crawlers, link prefetching, browser retries and caches may repeat it, and each repeat moved money. The amount and both accounts also end up in URLs, and so in logs and browser history.
- Replaced by: `POST /api/v1/transfers` with a JSON body. The old route is removed.
- Milestone: M1. A `POST` repeated by a client after a timeout still runs twice; idempotency keys are M3.

**9. Insufficient funds was answered with HTTP 500, and success with an empty body.**
- Where: `accounts/views.py:56-65` catches only `AccountNotFoundError`. The `BusinessException` raised at `accounts/usecases.py:47` is not caught. `accounts/views.py:60` returns 201 with no body. `accounts/views.py:62` and `accounts/usecases.py:48` are unreachable.
- Why it matters: **reproduced:** the client gets a 500 for an ordinary business refusal and cannot tell it from a crash. On success it learns nothing about what was done.
- Replaced by: typed errors mapped to statuses in the view, each with a `code` and a `detail`: 404 `account_not_found`; 409 `insufficient_funds`; 422 `invalid_amount`, `same_account`, `currency_mismatch`; 400 when the body cannot be read as a request. Success is 201 with the transfer.
- Milestone: M1.

### Accounts API

**10. `PUT` could set any balance, and `DELETE` removed an account with its money.**
- Where: `accounts/views.py:26-31` with `accounts/serializers.py:8` (balance writable); `accounts/views.py:22-24`.
- Why it matters: **reproduced:** `PUT` changed a balance from 1.00 to 1,000,000.00, and `DELETE` removed an account holding 1,000.00. Either one bypasses every rule of the transfer.
- Replaced by: `PUT` changes the name only and writes only that column, so it cannot write back a balance it read before a concurrent transfer. `DELETE` locks the row and is refused with 409 while the balance is not zero (`account_not_empty`) or the account appears in a transfer (`account_has_transfers`).
- Milestone: M1. An opening balance can still be set on `POST`; see section 5.

**11. `PUT` answered 204 with a body.**
- Where: `accounts/views.py:30`.
- Why it matters: a 204 response has no content by definition, so a client cannot rely on that body.
- Replaced by: 200 with the account.
- Milestone: M1.

**12. `POST` crashed on a missing or non-numeric balance.**
- Where: `accounts/views.py:45` calls `float()` on the raw value before any validation.
- Why it matters: **reproduced:** a body without `balance`, or with `"abc"`, is an unhandled exception and a 500.
- Replaced by: the body goes to the serializer, which answers 400. A missing `balance_minor` means zero.
- Milestone: M1.

**13. The API never returned an account's id.**
- Where: `accounts/serializers.py:8`. The detail and transfer URLs take the primary key (`README.md:41`).
- Why it matters: **reproduced:** a client that creates an account is not told the id it needs for every other call.
- Replaced by: `id` is part of the account representation.
- Milestone: M1.

**14. The account list had no defined order.**
- Where: `accounts/views.py:38`.
- Why it matters: PostgreSQL returns rows in no particular order without `ORDER BY`, so the list can change between calls.
- Replaced by: ordering by primary key.
- Milestone: M1. Pagination is M4.

### Configuration and security

**15. Secrets and unsafe defaults were committed.**
- Where: `financial_services/settings.py:23` (`SECRET_KEY`), `:26` (`DEBUG = True`), `:85-94` (MySQL as `root` with an empty password).
- Why it matters: the key signs sessions and tokens, and anyone can read it. `DEBUG` shows settings and source in error pages.
- Replaced by: `SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS` and the database settings are read from the environment with the standard library. `DEBUG` is off unless set. Without a secret key the application refuses to start unless `DEBUG` is on, and then it uses a key that `check --deploy` flags. `.env.example` documents the variables.
- **The 2021 key is still in the git history and must be treated as burned.** The history is kept on purpose, so the key must never be used anywhere.
- Milestone: M1.

**16. No authentication.**
- Where: `financial_services/settings.py:47` (`'DEFAULT_PERMISSION_CLASSES': []`).
- Why it matters: anyone who can reach the API can create accounts and move money.
- Replaced by: nothing yet.
- Milestone: M4.

### Platform and tests

**17. Django 1.11, no dependency file, no CI.**
- Where: `financial_services/settings.py:4` and `README.md:10-13` (Python 3.6, Django 1.11.0, Django Rest Framework 3.6.2, MySQL 5.6). There was no `requirements.txt` and no workflow.
- Why it matters: extended support for Django 1.11 ended on 1 April 2020, a year before this code was written. Without pinned dependencies the project could not be installed the same way twice.
- Replaced by: Python 3.12, Django 5.2.20 (LTS, supported until April 2028), Django REST Framework 3.18.3, psycopg 3.3.9 and PostgreSQL 16, pinned in `requirements.txt` and `requirements-dev.txt`; `docker-compose.yml`; `.github/workflows/ci.yml`.
- Milestone: M1. Lint and type gates are M5.

**18. APIs removed from Django, and Python 2 leftovers.**
- Where: `accounts/urls.py:1` and `financial_services/urls.py:16` (`django.conf.urls.url`); `financial_services/settings.py:125` (`USE_L10N`); `manage.py:10-12` (a Python 2 fallback); `accounts/migrations/0001_initial.py:3` and `0002_account_balance.py:3` (`from __future__ import unicode_literals`).
- Why it matters: the project does not start on a supported Django. Details are in section 4.
- Replaced by: `path()` routes, the dead setting removed, the current `manage.py`. The two 2021 migrations are left byte for byte as they were; the import in them does nothing on Python 3.
- Milestone: M1.

**19. The model and its migrations had drifted apart.**
- Where: `accounts/models.py:31` has a validator that `accounts/migrations/0002_account_balance.py:18` does not. `README.md:24` told users to run `makemigrations` as a build step, which would have generated a different local migration for each of them.
- Why it matters: **reproduced:** `makemigrations --check` against the 2021 models reports "Alter field balance on account".
- Replaced by: migration `0003` records the validator, and CI fails when models and migrations disagree.
- Milestone: M1.

**20. The tests needed tools that were not declared, and one of them never ran.**
- Where: `accounts/tests/test_models.py:2` imports `django_mock_queries`; `:19-37` is a plain class that takes the `mocker` fixture of pytest-mock. `README.md:26` says to run `python manage.py test`.
- Why it matters: Django's test runner collects only `unittest.TestCase` subclasses, so the documented command never ran that test. It also replaced the queryset with a mock, so it tested the mock library and not the query.
- Replaced by: pytest-django as the only runner, and a database test for `find_by_name`. pytest-mock and `django_mock_queries` are not used.
- Milestone: M1.

### Code structure

**21. Indirection that did nothing.**
- Where: `accounts/models.py:37-47` (getters and setters around plain attributes); `:18-19` (`find()` around `get(pk=...)`); `:5-13` (a test helper in the models module, and `create_account_dict()`, which nothing calls); `accounts/usecases.py:50-59` (each account saved by building a dict, validating it with `AccountSerializer` and calling `serializer.save()`); `accounts/views.py:1` (unused import).
- Why it matters: a serializer belongs at the HTTP boundary. Used for persistence inside the use case, it hid the fact that every save rewrote the whole row.
- Replaced by: plain attribute access and `save(update_fields=...)`.
- Milestone: M1.

**22. README text left over from a Spring Boot version.**
- Where: `README.md:96`.
- Replaced by: the phrase is removed. The rest of the 2021 essay is unchanged and now sits under "2021 design notes".
- Milestone: M1 for the phrase. The README is rewritten in M5.

## 2. Milestone map

| Milestone | Scope |
|---|---|
| **M1** (merged, pull request 1) | Python 3.12, Django 5.2 LTS, PostgreSQL 16, settings from the environment, pytest-django, CI. Money as integer minor units with a currency. Atomic, locked, recorded transfer behind `POST /api/v1/transfers`. Balance writable only through a transfer. |
| **M2** (section 6) | Double-entry ledger: journal entries and lines, balanced-entry enforcement, immutable entries with reversal, opening-balance migration, trial balance. |
| **M3** (section 7) | Idempotency keys on posting endpoints, a deduplicating bank-transaction import, one Celery task run on commit. |
| **M4** (section 8) | DRF viewsets and routers, auth and permissions, pagination, transaction search. |
| **M5** (section 9) | Lint and type gates in CI, Dockerfile, README rewritten, further decision records. |

## 3. Concurrency: measured results

The tests are in `accounts/tests/test_concurrency.py`; run them with `pytest accounts/tests/test_concurrency.py -v`. Each transfer runs in its own thread on its own database connection, against PostgreSQL 16.16 at its default isolation level, READ COMMITTED. The interleavings are forced: a barrier holds the 2021 transfers between their read and their write, and for `transfer()` the test waits until `pg_stat_activity` shows the expected number of sessions waiting for a lock. No test relies on a sleep being long enough or on threads happening to collide.

The 2021 algorithm is run from `accounts/tests/legacy_transfer_2021.py`, a test-only port. It keeps the four properties listed under defect 3. It uses integer minor units because the float column no longer exists, and it takes a `pause` callable that the tests use to hold it between read and write.

Measured on 2026-12-04 (Python 3.12.3, psycopg 3.3.9, PostgreSQL in Docker). Amounts are minor units.

| Scenario | 2021 algorithm | `transfer()` |
|---|---|---|
| Two transfers of 600 from an account holding 1,000, to two different accounts. The second starts while the first is between its read and its commit. | Both succeed. Balances 400, 600 and 600. The total goes from 1,000 to **1,600**. | The second waits for the row lock (PostgreSQL reports 1 session waiting; the committed balances are still 1,000, 0 and 0). After the first commits, the second is refused with `InsufficientFunds`. Balances 400, 600 and 0. Total **1,000**. One `Transfer` row. |
| Twenty transfers of 100 from an account holding 1,000, to one other account. | With all twenty held until every one has read: **20** report success. Balances 900 and 100, so 19 of the 20 reported transfers did not happen. | Started together on a barrier: **10** succeed and **10** are refused with `InsufficientFunds`. Balances 0 and 1,000. Ten `Transfer` rows that sum to 1,000. No balance goes negative. |
| A transfer of 300 from A to B and one of 200 from B to A, started while a third session holds the row of A, the lower primary key. | Not run. | Both wait for A (2 sessions waiting) and neither holds B: a `SELECT ... FOR UPDATE NOWAIT` on B succeeds. When A is released both complete. Balances 900 and 1,100. Two `Transfer` rows. No deadlock. |

The module's five tests passed in 30 consecutive runs.

The tests were also checked by breaking the code they protect:

- With the two rows locked source-first, not in primary-key order, the third test fails: the B-to-A transfer holds B while it waits for A. In a run that then released A, PostgreSQL aborted one of the two transfers with `deadlock detected`.
- Without `select_for_update()`, all 20 of the simultaneous transfers succeed instead of 10, and three of the five tests fail.

What these tests do not cover: more than one application process, isolation levels other than READ COMMITTED, and a `DELETE` of an account racing a transfer into it. The last one is locked in the same way but has no concurrency test.

## 4. Upgrade breaks, Django 1.11 to 5.2

These are the problems hit, in the order they appeared, running the 2021 code on Python 3.12 with Django 5.2.20. Each fix was checked against the Django 5.2 documentation and release notes.

1. **`ImproperlyConfigured: Error loading MySQLdb module. Did you install mysqlclient?`** The first failure is not about Django's version: the database driver was never listed anywhere. The engine is now `django.db.backends.postgresql` with psycopg 3. Django 5.2 supports PostgreSQL 14 and higher.
2. **`ImportError: cannot import name 'url' from 'django.conf.urls'`** (`financial_services/urls.py:16`, `accounts/urls.py:1`). `django.conf.urls.url()` was removed in Django 4.0. The routes use `path()`. One behaviour changes with it: `<int:pk>` passes an `int` to the view where the regular expression passed a `str`.
3. **`models.W042`: "Auto-created primary key used when not defining a primary key type"**. `DEFAULT_AUTO_FIELD` exists since Django 3.2. It is set to `BigAutoField`, which is what new Django projects use. Because the 2021 table has a 32-bit key, migration `0003` runs `ALTER TABLE "accounts_account" ALTER COLUMN "id" TYPE bigint`. That rewrites the table, which is fine at this size and would need planning on a large one.
4. **`makemigrations --check` reported a pending change** ("Alter field balance on account"). This is defect 19 and not a version problem, but the upgrade is what surfaced it. It is recorded in the same migration `0003`.
5. **`USE_L10N = True` does nothing.** The setting was deprecated in Django 4.0 and removed in 5.0. Django 5.2 raises no error or warning for the stale line; it is simply ignored. The line is removed.
6. **`ModuleNotFoundError: No module named 'django_mock_queries'`** when pytest collects the 2021 `accounts/tests/test_models.py`. Nothing declared that package or pytest-mock. See defect 20.

Checked and found not to need a change:

- Once those were dealt with, the 2021 models, serializers, views and use case ran unmodified: the 18 tests ported from 2021 passed on the first commit of this branch.
- `MIDDLEWARE` was already in the post-1.10 form. `USE_TZ = True` was already explicit (it became the default in 5.0).
- `include('rest_framework.urls', namespace='rest_framework')` is still valid, because that module sets `app_name`.
- `on_delete` became mandatory in Django 2.0; the 2021 models had no foreign key.
- `from __future__ import unicode_literals` in the two 2021 migrations does nothing on Python 3. Those files are left untouched.

Choices made from the documentation and not from an error:

- New constraints use `CheckConstraint(condition=...)`. The `check` argument is deprecated since Django 5.1.
- The data migration is separate from the schema migrations. The documentation advises against combining `RunPython` with schema changes in one migration on PostgreSQL, where a migration is one transaction.
- pytest-django is the only test runner. `python manage.py test` now reports "Found 0 test(s)", because the tests are plain functions and Django's runner collects only `unittest.TestCase` classes.
- The concurrency tests use `django_db(transaction=True)`. Inside an ordinary test, which is wrapped in a transaction, `select_for_update()` does not behave as it does in production.

Moving from MySQL to PostgreSQL changes the database under any existing data. No 2021 deployment is known to exist, and no data migration between the engines is provided.

## 5. Deliberately missing after milestone 1

Milestone 1 makes the existing feature set correct. It does not make the service fit to deploy.

**Authentication and permissions (M4).** Every endpoint is open. Combined with the next item, anyone who can reach the API can create money.

**A ledger (M2).** Balances are still a stored number that is updated in place. An opening balance set on `POST /api/v1/accounts/` creates money from nothing; it stays as a stopgap until opening-balance entries exist. `Transfer` rows are a log: nothing in the API changes or deletes them, but nothing in the database prevents it either, and there is no reversal.

**Idempotency (M3).** A client that repeats `POST /api/v1/transfers` after a timeout gets a second transfer.

**Reading transfers, pagination, search (M4).** There is no `GET` for transfers, and the account list is not paginated.

**Closing an account.** An account that has ever appeared in a transfer cannot be deleted, and there is no "closed" state to give it instead. This belongs with the ledger.

**Currencies.** Any three capital letters are accepted as a currency code. There is no list of valid codes, no exponent per currency and no conversion: a transfer between accounts in different currencies is refused. See the decision record.

**Limits and timeouts.** A transfer that would push a balance past the `bigint` maximum fails with an unhandled database error, a 500; the transaction rolls back. There is no `lock_timeout`, so a transfer waits for as long as another session holds its row.

**Tooling (M5).** No linter, formatter or type checker. No Dockerfile for the application. `requirements.txt` pins the direct dependencies only, with no lock file or hashes. The README is only partly updated.

**Operations.** No logging configuration, no health endpoint, no production server or static file setup. The Django admin and the DRF login views are still mounted; no model is registered in the admin.

**CI has not run.** The workflow was written where GitHub Actions cannot run. Its commands were run locally as written; the workflow itself is unverified until the branch is pushed.

**`manage.py check --deploy`.** With `DEBUG` off, a 67-character random `SECRET_KEY` and `ALLOWED_HOSTS` set, four findings remain. All four are about HTTPS, which does not exist until there is a deployment; none is fixed in this milestone, and no milestone in the map claims them yet.

- `security.W004`: `SECURE_HSTS_SECONDS` is not set.
- `security.W008`: `SECURE_SSL_REDIRECT` is not `True`.
- `security.W012`: `SESSION_COOKIE_SECURE` is not `True`.
- `security.W016`: `CSRF_COOKIE_SECURE` is not `True`.

With the values in `.env.example`, three more appear, as intended for a development configuration:

- `security.W009`: the secret key is the `django-insecure-` fallback used when `DEBUG` is on and no key is set.
- `security.W018`: `DEBUG` is `True`.
- `security.W020`: `ALLOWED_HOSTS` is empty.

With `DEBUG` off and no `SECRET_KEY`, the check does not run at all: the settings refuse to load.

## 6. Milestone 2: the ledger

Branch `modernize/m2-ledger`. The decisions and their alternatives are in [adr/0002-where-the-ledger-rules-live.md](adr/0002-where-the-ledger-rules-live.md).

### What changed

- **A balance is the sum of journal lines.** `journal_entry` and `journal_line` hold every movement of money. `accounts/ledger.py` is the only code that inserts lines or changes `Account.balance_minor`, which is now a cache of the lines.
- **An account has a type** (asset, liability, equity, revenue, expense) and an optional unique `code`. The type decides which side raises the balance.
- **A transfer owns one entry**: a debit to the destination, a credit to the source. `Transfer` stays as the business record and points at its entry. Transfers are between asset accounts.
- **An opening balance is an entry** against the equity account `OPENING-<currency>`. This closes the item in section 5 about money created from nothing by `POST /api/v1/accounts/`.
- **Existing balances became history.** Migration `0009` posts one opening entry per account that holds money. A test migrates a database from the pre-ledger schema and checks that every balance is unchanged and equals the sum of its lines; the migration is reversible.
- **The database holds the rules** (migration `0010`): an entry balances, per currency, checked at commit; the journal is append-only; a posted entry accepts no more lines; an entry is reversed at most once.
- **Reversal** (`ledger.reverse_entry`) posts the mirror entry, linked to the original. It has no endpoint until milestone 4.
- **`GET /api/v1/trial-balance`**, optionally `?as_of=YYYY-MM-DD`, computed from the lines in one query whatever the number of accounts.
- **`manage.py verify_ledger`** recomputes every balance from the lines and exits non-zero on a difference.
- `account_has_transfers` is now `account_has_history`: an account that appears in the journal cannot be deleted.

### Measured

On 2026-12-09, same machine and versions as section 3. 3,000 sequential transfers between two accounts, one connection, best of three runs.

| Code | Per transfer | Transfers a second |
|---|---|---|
| Milestone 1 (two balance updates, one `Transfer` row) | 2.02 ms | 494 |
| Milestone 2 (the same, plus one entry and two lines) | 2.61 ms | 383 |
| Milestone 2 with the triggers disabled | 2.51 ms | 398 |

The ledger adds 0.59 ms to a transfer, 29%. Of that, 0.10 ms is the triggers and the rest is the three extra inserts. This is one sequential client; it says nothing about contention.

Tests: 119, up from 82. Those that check the database rules write rows with the ORM, bypassing the service, and run in real transactions, because the balance trigger fires at commit. The property test (Hypothesis, 50 generated sequences of up to 25 transfers among four accounts) asserts that every cached balance equals the sum of its lines and that the trial balance balances. It was checked by breaking the balance update for one amount: it fails.

Eight concurrent reversals of one entry post exactly one; the other seven are refused.

### Deliberately missing after milestone 2

- **Accounting periods and a close.** Any entry can be posted with any date, including one in a period a real system would have locked.
- **Overdraft policy is fixed.** Every account except equity must stay at or above zero. There are no credit limits and no accounts that are allowed to be overdrawn.
- **Closing an account.** Still no "closed" state; an account with history can be neither deleted nor retired.
- **`TRUNCATE` and trigger removal.** Not prevented; the application still connects as the owner of the tables.
- **Pre-ledger transfers** have no entries. Their effect is inside the opening balances.
- **One hot row.** Every opening balance in a currency locks that currency's equity account. Fine for opening accounts; the pattern would not suit a busy revenue account (see the decision record).
- **No endpoint posts a general entry or a reversal.** That is milestone 4, with authentication. Idempotency is milestone 3.
- **The `bigint` overflow** of section 5 is unchanged (milestone 5).

## 7. Milestone 3: idempotency and the bank feed

Branch `modernize/m3-idempotency`. The decisions are in [adr/0003-the-idempotency-store.md](adr/0003-the-idempotency-store.md).

### What changed

- **`Idempotency-Key`** on `POST /api/v1/transfers` and `POST /api/v1/accounts/` (`accounts/idempotency.py`). The same key and request replays the stored response; a changed request is 422; a request whose first copy is still running is 409. The key, the work and the stored response commit together. This closes the idempotency item of section 5.
- **Advisory locks** (`accounts/locks.py`): transaction-scoped PostgreSQL locks on a name. Used for "this key is in flight" and for "one matcher per bank account".
- **Bank feed import**: `POST /api/v1/accounts/<id>/bank-transactions` stores the lines of a feed in `bank_transaction`. The bank's id for a line is unique per bank account, and the insert is one `INSERT ... SELECT FROM unnest(...) ON CONFLICT DO NOTHING RETURNING`, so a feed delivered twice stores nothing the second time and the response says how many lines were new.
- **One background task**, sent on commit. After an import that stored something, `transaction.on_commit` sends a Celery task that matches bank lines to journal entries: same account, same amount on the right side, dated within three days, each entry matched at most once. The task is safe to run twice.
- **Celery** with Redis as the broker. With no `CELERY_BROKER_URL` a task runs in the calling process, which is how the tests and a bare development setup run.

### Measured

On 2026-12-09.

| Scenario | Result |
|---|---|
| 16 simultaneous `POST /api/v1/transfers` with one key | 1 transfer. One 201 and fifteen 409 `idempotency_key_in_use`, in 5 runs of 5. |
| The same 16 requests without a key | 16 transfers. |
| A second request while the first is held mid-flight | 409 at once, without waiting. After the first commits, the same request replays its 201. |
| A request that raises after the transfer was made | 500. No transfer and no key are stored. The same key then succeeds. |

The tests were checked by breaking the code. Without the advisory lock, the in-flight test and the 16-request test fail. With the task sent inside the transaction instead of on commit, both on-commit tests fail.

The task was also run once on a real worker (`celery -A financial_services worker`, Redis 7 in Docker): the bank line was unmatched when the import returned and matched to the right entry after the worker ran, in 16 ms of task time. The test suite itself never uses a broker.

Tests: 155, up from 119.

### Deliberately missing after milestone 3

- **Keys are not scoped to a caller.** There are no callers yet; milestone 4 adds authentication, and a key should then belong to its user.
- **Nothing schedules the purge** of expired keys.
- **A bank line whose content changed** under the same id is treated as a duplicate and ignored. A real feed needs a rule for corrections.
- **A feed with no ids.** `external_id` is required. Deduplicating on date, amount and description would merge two genuine identical payments.
- **Matching is the simplest rule that works**: one bank line to one entry, exact amount. No many-to-one, no tolerance, no suggestions for a person to confirm, and one query per unmatched line.
- **No retry policy, no dead-letter handling, no monitoring** of the task. Late acknowledgement is on, so a task whose worker dies is delivered again.
- **Posting from a bank line.** An unmatched line does not create an entry.

## 8. Milestone 4: the API

Branch `modernize/m4-api`.

### What changed

- **Viewsets and a router** replace the function views for accounts, transfers and entries. Writes still go through the use cases: the viewsets do not use DRF's create and destroy mixins, because opening an account may post an entry and deleting one has rules. Actions that are not CRUD are routes of their own (`/entries/<id>/reversal`, `/accounts/<id>/bank-transactions`). A trailing slash is optional everywhere.
- **Authentication**: a token for programs, the session for the browsable API. Nothing is public. This closes the first item of section 5.
- **Permissions**: reading needs a login. `accounts.post_entries` and `accounts.reverse_entries` are separate Django permissions, so the person who prepares entries need not be the one who can undo them.
- **Idempotency keys belong to a user.** The table gained a user column and the key is unique per user. Keys stored before had no user and are deleted by migration `0012`; a request first sent before that deploy and repeated after it would run twice.
- **Cursor pagination on every list**, ordered by primary key. The account list was a bare JSON array and is now a page.
- **The journal over HTTP**: list, read, post a general entry, reverse. No update or delete route exists.
- **Search** on `GET /api/v1/entries`: memo substring, account, amount range, date range. Account and amount are tested on the same line with `EXISTS`, not a join, so an entry is returned once.
- **One error path.** A view lets a `DomainError` escape and DRF's exception handler turns it into `{code, detail}` with the right status. The idempotency wrapper catches it first so that a refusal can be stored.
- **Reading transfers and bank lines**, which had no `GET`.

### The search index, and what the test found

The first version put a trigram GIN index on `memo` and filtered with the ORM's `memo__icontains`. `test_search_uses_the_index` reads the plan, and it failed: the plan was a sequential scan even with sequential scans disabled. Django compiles `icontains` on PostgreSQL to `UPPER(memo) LIKE UPPER('%rent%')`, and an index on `memo` cannot serve a comparison on `UPPER(memo)`. The index is now on the expression `UPPER(memo)`.

Trigram was chosen over full-text search because the question users ask of a memo is "contains this string", including fragments of invoice numbers and references, which full-text search does not match. The cost is the three-character minimum on `q`: a pattern shorter than one trigram cannot use the index.

### Measured

On 2026-12-09, PostgreSQL 16 in Docker, 300,000 entries with two lines each, loaded with SQL. Execution time from `EXPLAIN ANALYZE`, best of five, for the query the list endpoint runs (the filter, newest first, one page).

| Query | With the index | Index dropped |
|---|---|---|
| `q` matching 1 entry | 1.21 ms, bitmap scan of the trigram index | 40.31 ms, parallel sequential scan |
| `q` matching 111 entries | 2.81 ms, bitmap scan of the trigram index | 38.17 ms, parallel sequential scan |
| `q` matching 37,500 entries (one in eight) | 0.14 ms, walks the primary key backwards and stops at a full page | 38.39 ms, parallel sequential scan |

In the third row the planner does not use the trigram index, and is right not to: with one entry in eight matching, reading the newest rows until 50 match is cheaper. With the index dropped it loses that plan as well. An expression index also gives the planner statistics on `UPPER(memo)`, and without them it could no longer tell that the pattern was common.

Paging, same table:

| Page | Time |
|---|---|
| By cursor, 280,000 rows deep (`id < 20000 ORDER BY id DESC LIMIT 50`) | 0.01 ms |
| The same page by `OFFSET 280000` | 22.03 ms |

The entry list runs 2 queries for a page of any size (the entries with their reversals, then all their lines); a test holds that number. Tests: 202, up from 155.

### Deliberately missing after milestone 4

- **No OpenAPI description.** The README is the reference.
- **Permissions are global.** No tenants, no entities, no per-account rights, and no rule that the user who posts an entry cannot be the one who reverses it; the two permissions only make that separation possible.
- **No approval step.** An entry is posted the moment it is sent. There is no draft state and no second person.
- **No audit of who posted what.** An entry does not record its user.
- **Token handling is the minimum**: one token per user, no expiry, no rotation, created from the command line.
- **No rate limiting.**
- **The amount filter has no index.** It is a range test on the lines of each candidate entry. Combined with `q`, `account` or a date range it is cheap; alone on a large journal it scans.
- **Search is on the memo only**, not on account names or bank descriptions, and there is no ranking.

## 9. Milestone 5: delivery

Branch `modernize/m5-delivery`. The goal: someone else could run, review and deploy it.

### What changed

- **Lint in CI** (`ruff check`): pycodestyle, pyflakes, import order, bugbear, pyupgrade and the Django rules. The formatter is not adopted: applying it would have rewritten about 640 lines in a pull request that is otherwise small.
- **A type check in CI** (`mypy` with the Django and DRF plugins) on the service layer: `errors`, `ledger`, `locks`, `usecases`, `bank`, `search` and `idempotency`. Views, serializers and tests are not checked.
- **The deployment checklist in CI**: `manage.py check --deploy --fail-level WARNING` with production settings. It reports nothing. The four HTTPS findings of section 5 are closed: with `DEBUG` off the settings turn on the HTTPS redirect, HSTS with subdomains and preload, and secure cookies. `/healthz` is exempt from the redirect.
- **A Dockerfile**: Python 3.12 slim, dependencies in their own layer, static files collected at build time and served by WhiteNoise, gunicorn as a non-root user. CI builds it. `docker compose --profile app up` runs the migrations once, then the web process and a worker.
- **`GET /healthz`**: 200 when the process can reach the database, 503 when it cannot.
- **`lock_timeout`** on every database connection (`DB_LOCK_TIMEOUT_MS`, default five seconds). A request cancelled by it is answered with 503 `busy` and `Retry-After`, and has written nothing. This closes "there is no `lock_timeout`" in section 5.
- **The `bigint` limit** (section 5: "fails with an unhandled database error, a 500"). An amount above 2^63 - 1 is refused as `invalid_amount` or `invalid_entry`; a balance that would pass it as `balance_limit_exceeded`, 409; an account id no `bigint` can hold is `account_not_found`.
- **Logging** to the standard streams, one line per record.
- **The README** is rewritten as the account of 2021 to 2026. The 2021 design essay moved, unchanged, to `docs/DESIGN_NOTES_2021.md`.
- The decision records for the ledger rules and the idempotency store were written with their milestones (0002, 0003).

### Checked

On 2026-12-09.

- The image was built and started with `docker compose --profile app up`: the migration container ran and exited, web and worker reported healthy, and the worker registered `match_bank_transactions`. The web process runs as the user `app`.
- Against that container: `/healthz` answered 200 over plain HTTP. `/api/v1/accounts` over plain HTTP answered 301 to `https://`. With `X-Forwarded-Proto: https` it answered 401 for missing credentials, and responses carried `Strict-Transport-Security: max-age=31536000; includeSubDomains; preload`. The admin's stylesheet was served with its hashed name.
- The lock-timeout test holds an account's row lock in another session, sets a 100 ms timeout, posts a transfer with an idempotency key and asserts: 503, `Retry-After`, balance unchanged, no key stored, and the retry with the same key succeeds.

Tests: 211, up from 202.

### Migrations on a large, live table

Every migration here runs in seconds on a small database. Several would not be safe as written on a table with millions of rows and traffic, and it is worth saying which and what would replace them.

The model is the float-to-integer change of milestone 1, which is already written the safe way, as three migrations: **expand** (`0004` adds the new columns, nullable or with a default, which PostgreSQL does without rewriting the table), **backfill** (`0005` fills them, in a migration of its own so that no schema lock is held while rows are updated), **contract** (`0006` drops the old column and adds the constraint). On a large table the backfill would also run in batches outside a single transaction, and the application would be deployed between the steps, writing both columns before the contract.

| Migration | What it does as written | On a large, live table |
|---|---|---|
| `0006`, `0008`: `AddConstraint` with a `CHECK` | Scans the whole table while holding a lock that blocks reads and writes | Add the constraint `NOT VALID` (instant), then `VALIDATE CONSTRAINT` in a second migration, which scans without blocking writes |
| `0008`: replaces the non-negative `CHECK` on accounts | Drop and add in one transaction; the add scans | The same two steps, adding the new constraint before dropping the old one |
| `0013`: `AddIndex` for the trigram and date indexes | `CREATE INDEX` blocks writes to `journal_entry` for the whole build | `AddIndexConcurrently` in a migration with `atomic = False` |
| `0013`: `AddField` of a non-null foreign key on `idempotency_key` | Safe only because `0012` emptied the table | Add it nullable, backfill, then set `NOT NULL` through a validated `CHECK` |
| `0009`: opening balances | One transaction, one entry per account | Batches, and idempotent so that it can be resumed |

With `lock_timeout` set, a migration that cannot get its lock within five seconds fails and can be retried, where before it would have waited behind one long transaction while every new query on the table waited behind the migration.

### Deliberately missing after milestone 5

- **No deployment.** The image runs under Compose on one machine. There is no infrastructure code, no registry, no release pipeline and no rollback procedure.
- **No metrics, tracing or error reporting.** Logs only.
- **No dependency lock file or hashes**, and no automated dependency updates or vulnerability scan.
- **No code formatter and a partial type check**, as described above.
- **No load test.** Every number in this document is from one machine and mostly from one client.
- **The application connects as the owner of its tables.** A separate role without `TRUNCATE`, and without the right to drop the journal triggers, is the missing half of the append-only guarantee.
- **Secrets come from environment variables.** There is no secrets manager and no key rotation.
- **The product gaps** listed at the end of sections 6 to 8: periods and a close, approvals, an audit trail, entities, currencies.

## 10. Closing pass

Branch `modernize/m6-closing`. Three items that earlier sections listed as missing, small enough to finish.

- **Who posted an entry.** `journal_entry.posted_by` is set from the authenticated user on every entry the API posts: opening balances, transfers, general entries and reversals. It is `NULL` on entries made by a migration. The foreign key is `PROTECT`, not `SET NULL`, because clearing it would be an update of a posted entry, which the journal refuses; a test checks that a user who has posted cannot be deleted. This closes "no audit of who posted what" in section 8. It records the user and nothing else: no address, no reason, no history of reads.
- **An OpenAPI description**, generated by drf-spectacular at `GET /api/v1/schema`, with a page at `/api/v1/docs`. The views carry the annotations the generator cannot infer: the `Idempotency-Key` header, the refusals of each operation, and the search parameters. CI runs the generator with warnings as errors, so an endpoint that it would have to guess at fails the build. This closes "no OpenAPI description" in section 8.
- **The formatter.** `ruff format` is applied in a commit of its own that changes nothing else, and CI checks it. Generated migrations are left as `makemigrations` wrote them. This closes "no code formatter" in section 9.
- **A read-only admin** for accounts, entries with their lines, transfers and bank lines. Section 5 noted that no model was registered.

Tests: 215, up from 211.

### What remains missing

The product gaps, which are the real distance between this and an accounting system, are unchanged and are not small:

- **Accounting periods and a close**: locking a period, and refusing or redirecting entries dated inside it.
- **An approval step**: a draft entry, a second person, and the rule that the approval is what posts it.
- **Entities and currencies**: more than one set of books, intercompany entries, conversion and revaluation, consolidation.
- **Receivables and payables**: invoices, bills, payments applied to them, aging.
- **Reconciliation as a workflow**: suggested matches for a person to confirm, many-to-one matches, and posting from an unmatched bank line.

And on the engineering side: no deployment or infrastructure code, no metrics or tracing, no load test, a partial type check, dependencies pinned without hashes, and an application that connects as the owner of its tables.

## 11. Milestone 7: periods and the close

Branch `modernize/m7-periods`. The decisions are in [adr/0004-periods-and-the-close.md](adr/0004-periods-and-the-close.md). This is the first of eight milestones that work through what section 10 lists as missing.

### What changed

- **Accounting periods** (`accounting_period`): a name and a span of dates, open or closed. Two periods cannot share a day (an exclusion constraint on the date range).
- **A closed period refuses entries.** A trigger on `journal_entry` holds the rule for every writer; the API answers 409 `period_closed`.
- **A close and a posting cannot interleave.** Postings hold an advisory lock in shared mode; a change to a period takes it exclusively.
- **The year-end entry**: `transfer_income` on a close posts revenue and expenses to zero as of the period's last day, with the result to `RETAINED-<currency>`. Reopening reverses it.
- **Reopening** is explicit and recorded. Creating, closing and reopening periods need a third permission, `accounts.close_periods`.
- **Closing an account**: `POST /api/v1/accounts/<id>/close` retires an account whose balance is zero. It keeps its history and takes no new lines, in the service and in the database. This closes "closing an account" in sections 5 and 6.
- Endpoints: `/api/v1/periods`, `/periods/<id>/close`, `/periods/<id>/reopen`, `/accounts/<id>/close`, `/accounts/<id>/reopen`.

### Measured

On 2026-12-09, 3,000 sequential transfers, best of three, two runs each.

| Code | Per transfer |
|---|---|
| Before this milestone | 2.70 and 2.74 ms |
| First version: the service checks the period, then the trigger does | 3.30 and 3.27 ms |
| As merged: the trigger is the only check | 2.91 and 2.69 ms |

The first version cost 0.57 ms a transfer, 21%, for a rule that almost never fires. The two runs of the final version differ by more than its distance from the baseline, so its cost is within the noise of this measurement.

A test holds a posting dated in November open, starts a close of November, and asserts that PostgreSQL reports one session waiting on an advisory lock and that the period is still open. When the posting commits, the close completes; the entry is inside the period, and the next posting is refused. That test was not checked by removing the lock.

Tests: 231, up from 215.

### Deliberately missing after milestone 7

- **No fiscal calendar.** Periods are created one at a time. Nothing says which one ends a year or that they close in order.
- **Dates outside every period are open.** A production system would refuse them.
- **A close only locks.** It does not require the bank lines to be matched or anything to be reviewed.
- **No soft close**: a state where only some users may still post.

## 12. Milestone 8: approvals

Branch `modernize/m8-approvals`. The decisions are in [adr/0005-approvals-and-separation-of-duties.md](adr/0005-approvals-and-separation-of-duties.md).

### What changed

- **Draft entries** (`draft_entry`, `draft_line`), outside the journal. A draft moves nothing and appears in no balance or report.
- **The approval is the posting event.** Approving a draft posts the journal entry in the same transaction. The ledger's checks run then, against the accounts as they are then. A draft that cannot be posted stays pending.
- **A draft whose period closed while it waited** is refused with `period_closed`; the approver can give another date.
- **Nobody approves their own draft**, in the service and in a `CHECK` constraint.
- **Nobody reverses an entry they posted or prepared**, whatever permissions they hold. This closes the gap section 8 named: "no rule that the user who posts an entry cannot be the one who reverses it".
- **Per-account posting rights.** An account can be restricted to a list of users. The check is in the ledger, so it covers every way of posting. This closes "permissions are global" for posting.
- `journal_entry.prepared_by` records the preparer next to `posted_by`, the approver.
- Three permissions: `prepare_entries`, `approve_entries`, `manage_account_access`. `post_entries` still posts directly; withhold it to make approval mandatory.
- Endpoints: `/api/v1/drafts`, `/drafts/<id>/approve`, `/reject`, `/withdraw`, and `/accounts/<id>/access`.

### Measured

- Eight approvers approving one draft at the same moment: one entry posted, seven told `draft_already_decided`.
- A draft for all of an account's balance, prepared before a one-cent transfer out of that account: the approval is refused with `insufficient_funds` and the draft stays pending.

Tests: 250, up from 231.

### Deliberately missing after milestone 8

- **One approver, one step.** No chains, no thresholds by amount, no delegation.
- **A draft cannot be edited**, only withdrawn and prepared again.
- **Reading is not restricted.** A restricted account and its lines are visible to every authenticated user.
- **Nothing reviews how permissions are granted.** A user with `post_entries` bypasses approval by design.
- **No notification** to approvers that something is waiting.

## 13. Milestone 9: reconciliation

Branch `modernize/m9-reconciliation`. The decisions are in [adr/0006-reconciliation-as-a-workflow.md](adr/0006-reconciliation-as-a-workflow.md). This milestone replaces the matching of section 7 and closes that section's missing items about bank lines, matching and task failures. Scheduling the key purge and monitoring the task are left for the operations milestone.

### What changed

- **Matches are rows** (`bank_match`, `bank_match_item`) with any number of bank lines and entries, whose amounts must agree. The one-to-one column `matched_entry` is removed in three migrations, with existing matches converted.
- **The matcher only suggests.** A person confirms or rejects, with a permission of its own, `accounts.reconcile`. A rejected suggestion is not made again.
- **One bank line for several entries**: when no single entry has the amount, the matcher tries sums of two or three.
- **An entry between two bank accounts** can be matched on each. Section 7's design allowed one side only.
- **Manual matches** of any shape that adds up.
- **Posting from a bank line** that has no entry: one call posts the entry and records the match.
- **Corrections from the bank**: a stored id with new content updates the line, keeps the old content as a revision and, if the amount changed, rejects the match the line was in. The journal is never touched.
- **Feeds without ids**: an id is derived from each line's content and its position among identical lines.
- **Task retries and a dead-letter list**: five retries with backoff on database errors, then a row in `failed_task`; `manage.py retry_failed_tasks` sends them again.
- Endpoints: `/api/v1/bank-matches`, `/bank-matches/<id>/confirm`, `/reject`, `/accounts/<id>/suggest-matches`, `/accounts/<id>/bank-transactions/<line>/post`. The bank-line list filters by `state` and shows each line's match.

### Checked

- A test migrates a database from the schema before this milestone, with one matched and one unmatched bank line, to the current one, and back: the match becomes a confirmed match of one line and one entry, and returns to the column.
- The task tests run through Celery's own task tracer, in process: a database error is attempted six times (the first and five retries) and then recorded; any other error is recorded after one attempt. Retries on a real worker with a broker were not run for this milestone.

Tests: 264, up from 250.

### Deliberately missing after milestone 9

- **No automatic confirmation**, even of exact matches, and no bulk confirm.
- **The matcher is simple**: exact amount, or a sum of two or three entries from at most twelve candidates. No tolerance for fees, no several-lines-to-one-entry suggestions, no use of the description.
- **The matcher runs on import**, not when an entry is posted.
- **Generated ids are weaker than real ones** (see the decision record), and a line with one cannot be recognised as corrected.
- **A correction never posts anything.** The adjusting entry is a person's work.
- **The dead-letter list is in the application database.** A failure caused by the database being unreachable cannot be recorded there.
- **A close does not require the period's bank lines to be reconciled.**
- **Posting from a bank line needs `post_entries`**; it cannot create a draft for approval.

## 14. Milestone 10: receivables and payables

Branch `modernize/m10-receivables`. The decisions are in [adr/0007-receivables-payables-and-the-control-account.md](adr/0007-receivables-payables-and-the-control-account.md).

### What changed

- **Parties**: customers and vendors.
- **Invoices and bills** (`invoice`, `invoice_line`), one model with a kind. A draft posts nothing. Issuing posts one entry against the control account, `AR-<currency>` or `AP-<currency>`.
- **Control accounts are closed to users.** Only this module posts to them, so their balance always equals the outstanding amount of the open documents. `verify_ledger` now checks that.
- **Invoice numbers without gaps**, from a locked counter row, not a database sequence.
- **Payments**, applied in full to one or more open documents of a party, under the documents' row locks. Voiding a payment reopens what it paid.
- **Voiding a document** that has no payments reverses its entry.
- **Aging**: `GET /api/v1/aging?kind=receivable` returns, per party, what is outstanding by days past due, as of any date, in one query.
- Endpoints: `/api/v1/parties`, `/invoices`, `/invoices/<id>/issue`, `/void`, `/payments`, `/payments/<id>/void`, `/aging`.

### Measured

- Twelve invoices issued at the same moment: numbers 1 to 12, no gap and no duplicate.
- An invoice that takes a number and then fails to post (its date is in a closed period): the next invoice gets that number.
- Eight simultaneous payments for the whole of one invoice: one applied, seven refused with `invoice_not_open`; the control account ends at zero.
- Aging over 15 parties: one query.

Tests: 287, up from 264.

### Deliberately missing after milestone 10

- **No money on account**: a payment must be applied in full when it is recorded, and cannot be re-applied later.
- **No credit notes, no editing of an issued document.** A correction is a void and a new document.
- **No tax, discounts, or payment terms** beyond a due date (30 days by default).
- **One currency per document**, and the payment must be in it.
- **Bills are not approved.** Issuing a bill needs the right to post; it does not go through a draft and an approver.
- **Issuing invoices is serialized** by the counter row. That is the price of gapless numbers.
- **No statements, reminders or recurring invoices.**

## 15. Milestone 11, part one: entities

Branch `modernize/m11a-entities`. The decisions are in [adr/0008-entities-and-intercompany.md](adr/0008-entities-and-intercompany.md). Milestone 11 is split in two: this part is several sets of books; the next is currencies and consolidation.

### What changed

- **Entities** (`entity`): a code, a name, a base currency and an optional parent. Every account belongs to one. Existing accounts joined `MAIN`.
- **An entry balances within each entity it touches**, per currency: in the service and in the database trigger, which now groups by the account's entity.
- **Intercompany transfers**: one entry of four lines through a pair of mirror accounts, `IC-<code>-<currency>`, whose balances are always opposite. An ordinary transfer across entities is refused.
- **Per entity**: account codes, opening-balance and retained-earnings accounts, receivable and payable control accounts, invoice numbers.
- **The trial balance** totals per entity and can be filtered to one.
- A permission, `accounts.manage_entities`. Endpoints: `/api/v1/entities`, `/api/v1/transfers/intercompany`; accounts take an `entity`.

### Checked

- An entry that debits one entity's bank and credits another's, written directly to the tables: refused at commit.
- A transfer of 5,000 from parent to subsidiary, then 7,000 back: the mirror accounts read +5,000 and -5,000, then -2,000 and +2,000, through the same two accounts.
- A migration test takes a database from before this milestone forward (its account is in `MAIN`) and back.

Tests: 300, up from 287.

### Deliberately missing after this part

- **Permissions do not know about entities.**
- **Periods are shared by all entities.**
- **Intercompany transfers need one currency**, and nothing settles a balance except another transfer.
- **No consolidated report yet**, and no currency conversion: the next part.

## 16. Milestone 11, part two: currencies

Branch `modernize/m11b-currencies`. The decisions are in [adr/0009-currencies-revaluation-and-consolidation.md](adr/0009-currencies-revaluation-and-consolidation.md). This closes "currencies" in section 5, which had stood since milestone 1.

### What changed

- **Decimal places per currency** (`currency`, with the ISO 4217 exceptions built in) and **dated exchange rates** (`exchange_rate`).
- **A line carries a base amount**: `debit_base` and `credit_base`, in the base currency of the account's entity, `NULL` when they equal the amount. No existing row was rewritten.
- **An entry balances within each entity in base amounts.** The per-currency rule is gone, in the service and in the trigger. An entry in two currencies is now possible.
- **Conversion** at the rate of the entry's date, half to even, with a rule for the rounding difference. A missing rate is a refusal, `rate_not_found`.
- **Exchange** between two asset accounts of an entity in different currencies.
- **Revaluation**: one entry brings the base value of every foreign asset and liability of an entity to the rate of a date, against `FX-GAIN` and `FX-LOSS`.
- **The year-end close** empties foreign income accounts in both columns.
- **Consolidation**: a report of an entity and its subsidiaries in one currency, with intercompany balances removed and the translation adjustment shown.
- The trial balance has `base_totals` per entity, and `balanced` is about those.
- Endpoints: `/api/v1/currencies`, `/exchange-rates`, `/exchanges`, `/entities/<id>/revalue`, `/entities/<id>/consolidation`.

### What a test found

The first version of the constraint "both base amounts or neither" was `(both NULL) OR (debit_base >= 0 AND credit_base >= 0)`. A test inserted a line with one base amount and the other `NULL`, expecting a refusal, and the insert went through: `credit_base >= 0` is unknown when `credit_base` is `NULL`, and a `CHECK` lets unknown pass. The constraint now says `IS NOT NULL` explicitly.

### Checked

- 100.00 euros bought for 110.00 dollars: the euro line stores 10,000 and a base of 11,000; the dollar line stores no base.
- 0.33 + 0.34 against 0.67 euros at 1.0837: base amounts 36 + 37 and 73.
- A foreign entry reversed after the rate moved from 1.10 to 1.50: the account returns to zero in both columns.
- Revaluation at 1.20 of 150.00 euros carried at 165.00 and a loan of 50.00 carried at 55.00: a gain of 15.00 and a loss of 5.00; the balances in euros unchanged; a second run posts nothing.
- An invoice issued at 1.10 and paid at 1.20: the control account is left at zero euros and minus 10.00 dollars, and revaluation posts the 10.00 as a gain.
- A dollar parent and a euro subsidiary with an intercompany loan: consolidated, the two intercompany accounts are removed and cancel exactly; with the rate at 1.20, cash translates at 1.20, the sale at 1.10, and the difference appears as the translation adjustment.

Tests: 327, up from 300.

### Deliberately missing after milestone 11

- **No source of rates.** They are entered through the API.
- **No triangulation**: a rate between two currencies must be stored in one direction or the other.
- **Realized and unrealized differences share two accounts.**
- **Consolidation is the minimum**: no minority interests, no elimination of intercompany revenue and expense, and it reads every line up to the date.
- **Drafts and intercompany transfers** are single-currency.
- **Lines posted in a foreign currency before this milestone** count at one to one until revalued.

## 17. Milestone 12: hardening the database

Branch `modernize/m12-hardening`. The decisions are in [adr/0010-hardening-the-database.md](adr/0010-hardening-the-database.md).

### What changed

- **A database role for the application** (`manage.py setup_app_role`): rows only, no `TRUNCATE`, no `UPDATE` or `DELETE` on the append-only tables, and no ownership, so it cannot alter a table or drop a trigger. The Compose profile migrates as the owner and runs web and worker as the role. This closes "the application connects as the owner of its tables" (sections 6 and 9).
- **Accounts that keep no balance on their row** (`balance_derived`): no row lock and no write per posting. The opening-balance accounts use it, which closes "one hot row" in section 6.
- **Overdraft limits** per account, in the service and in a `CHECK` constraint. This closes "overdraft policy is fixed" in section 6.
- **Non-blocking migrations from here on**: an `AddConstraintNotValid` operation, and `manage.py check_migrations` in CI.
- **Search** by account name or code and by the description of a matched bank line.

### Measured

- **The amount filter** (section 8 said it scans): on 300,000 entries, 17.25 ms for an amount 300 entries have, 7.40 ms for one 660 have, 0.04 ms for one all have. With partial indexes on both amount columns: 5.79, 9.06 and 0.05 ms. Not added.
- **Concurrent account openings**: the second no longer waits for the first (a test with a 300 ms lock timeout). Throughput on a busy machine: 223 accounts a second before, 225 and 318 after. Inconclusive; no speed-up is claimed.
- **The application role**: eleven statements refused for lack of privilege, among them `TRUNCATE`, `UPDATE journal_line`, `DROP TRIGGER`, `ALTER TABLE ... DISABLE TRIGGER ALL` and `DROP TABLE`. Under Compose, the web process reported `current_user` as the role and its `TRUNCATE` was refused.

Tests: 350, up from 327.

### Deliberately missing after milestone 12

- **The earlier blocking migrations are not rewritten** (section 9 says what each would be).
- **Unique constraints on existing tables** have no non-blocking operation here; the check flags them and says what to do by hand.
- **The control accounts** for receivables and payables still take a row lock per posting.
- **No ranking in search.**
- **The owner's credentials** are as powerful as before. Who holds them is outside this repository.

## 18. Milestone 13: operations

Branch `modernize/m13-operations`. The decisions are in [adr/0011-operating-the-service.md](adr/0011-operating-the-service.md).

### What changed

- **Metrics** at `GET /metrics` for Prometheus, behind a bearer token: requests, latency, entries posted, refusals by code, lock timeouts, failed tasks, throttled requests. Summed across gunicorn's worker processes.
- **A request id** on every response and every log line.
- **Tracing**, optional, with OpenTelemetry: the request, its SQL statements without their values, and the tasks it sends.
- **Error reporting**, optional, to Sentry: unhandled exceptions only, stripped of bodies, cookies, credentials and user details.
- **Tokens expire** after 30 days and can be rotated at `POST /api/v1/token/rotate`.
- **Rate limits**: 600 requests a minute per user, and 20 failed authentications a minute per address.
- **A dependency lock with hashes** (`requirements.lock`), installed with `--require-hashes` in the image, checked and scanned in CI.
- **The idempotency-key purge runs daily** from Celery beat.
- **The type check covers the whole application.**

This closes, from section 9: no metrics, tracing or error reporting; no dependency lock or vulnerability scan; a partial type check. From section 8: token handling is the minimum; no rate limiting. From section 7: nothing schedules the purge; no monitoring of the task.

### What was found on the way

- **The limit for callers without credentials never ran.** DRF authenticates before it throttles, so those callers got 401 and were never counted. The test expected 429 and got 401. It is now a middleware that counts 401s per address.
- **Log lines for refused requests had no request id** under the real server. Django writes them after the middleware has returned, by which time the id had been reset. Seen in the container's log, then fixed and tested.
- **The image did not build**: the metrics directory was created after the step that first imports the application.

### Checked

- The Compose profile was built from the lock file and started. Three gunicorn workers answered ten requests; `/metrics` reported the totals across them (7 requests to the account list, 3 health checks). Without the token it answered 401. Celery beat started with its scheduler.
- A traced transfer of 4,242: every SQL statement is a child of the request's span and none contains 4242.
- `pip-audit` on the lock: no known vulnerabilities in 59 packages on 2026-12-09.

Tests: 363, up from 350.

### Deliberately missing after milestone 13

- **Nothing alerts.** No alert rules, no dashboards, no log aggregation.
- **The failed-authentication limit is per address.** Many addresses defeat it; users behind one share it.
- **Tokens are still DRF's**: one per user, no scopes, stored unhashed.
- **No automated dependency updates.**
- **Tracing and error reporting were tested in process**, with an in-memory exporter and a captured event, not against a collector or a Sentry server.

## 19. Milestone 14: load and deployment

Branch `modernize/m14-load-and-deploy`. The decisions are in [adr/0012-proof-under-load-and-deployment.md](adr/0012-proof-under-load-and-deployment.md); the release procedure is [RELEASE.md](RELEASE.md).

### What changed

- **A load test** (`loadtest/loadtest.py`) that ends with a verdict on the books, and runs in CI against the Compose profile.
- **Tests for the three cases section 3 listed as not covered**: several processes (the load test), a delete racing a transfer in both orders, and isolation levels above the default.
- **Serialization failures and deadlocks are a retryable 503**, like a lock timeout. They were a 500.
- **Kubernetes manifests** (`deploy/base/`), rendered and validated against the Kubernetes schemas in CI.
- **A release pipeline** (`.github/workflows/release.yml`) and its procedure, with the rule that makes a rollback safe.
- The image runs as a numbered non-root user and starts with a read-only root filesystem.

### Measured

On 2026-12-09, against the Compose profile on this machine: PostgreSQL 16, three gunicorn workers connecting as the restricted role, 32 clients in 4 processes.

| Run | Requests | A second | Median | p95 | p99 | Result |
|---|---|---|---|---|---|---|
| 20 accounts, 30 s | 7,498 | 249 | 127 ms | 152 ms | 179 ms | 3,836 transfers; 1,013 keyed requests sent three times each made one transfer; the accounts held 20,000,000 of 20,000,000 |
| 3 accounts, 20 s | 4,497 | 221 | 141 ms | 166 ms | 297 ms | 2,316 transfers; 606 keyed requests each made one; 3,000,000 of 3,000,000 |

No request was answered with anything but 200 or 201. The server's log has no deadlock. `verify_ledger` passed after each run.

The latency is queueing, not work: 32 clients share three synchronous workers, so a request waits for about ten others. It is not a statement about capacity.

Under REPEATABLE READ and under SERIALIZABLE, two transfers of 600 from an account holding 1,000, the second started before the first committed: the first succeeds; the second fails with SQLSTATE 40001; balances 400, 600 and 0; total 1,000.

Tests: 368, up from 363.

### Deliberately missing after milestone 14

- **Nothing has been deployed.** The manifests are validated, not applied. The release job has not run.
- **The load test is a correctness test**, twenty to thirty seconds long. No soak test, no capacity figure, no test with the database or Redis failing underneath.
- **The service does not retry** a retryable error itself.
- **No backup or restore.**

## 20. What remains

Sections 5 to 19 each end with what they left out. Collected, and with what later milestones closed removed, this is what stands between this repository and a system someone could keep their books in.

**The product**
- A fiscal calendar: periods that are generated, closed in order, and say which one ends a year. A close that checks something (bank lines reconciled, a review done) before it locks.
- Approval beyond one step by one person: chains, thresholds, delegation, notification. Bills and entries posted from bank lines going through it.
- Receivables and payables past the minimum: tax, credit notes, money on account, discounts, statements, reminders.
- Reconciliation that learns: tolerance for fees, several bank lines to one entry, matching on text, automatic confirmation above some confidence.
- Consolidation past the minimum: minority interests, elimination of intercompany revenue and expense, period balances so that it does not read every line.
- A source of exchange rates, and triangulation between currencies.
- Reading restricted by entity and by account, and an audit log of who read what.
- Reports: a balance sheet, an income statement, a cash-flow statement. Only the trial balance, aging and consolidation exist.

**The engineering**
- A deployment that has carried traffic, with the database, Redis and the network defined in code.
- Backup, restore and point-in-time recovery, and a rehearsal of them.
- Alerting, dashboards and log aggregation on top of the metrics, traces and error reports.
- A capacity test and a soak test.
- Authentication for an API product: scopes, hashed tokens, single sign-on.
- The blocking migrations of sections 9 and 17, which are documented and not rewritten.

Nothing in the first list is a small job, and none of it was the aim. The aim was to take a prototype that was wrong in specific, demonstrable ways and replace each wrong thing with one that can be shown to be right, by a test or a measurement that is in the repository.
