# financialapipy

A small accounting API on Django and PostgreSQL: a double-entry journal that the database keeps balanced and append-only, with entities and currencies, accounting periods, approvals, receivables and payables, bank reconciliation and search.

It is also a before-and-after. I wrote the first version in 2021 as a prototype, on Django 1.11 and MySQL. In December 2026 I rebuilt it in fourteen milestones, one pull request each, the way I would build it now. The 2021 code is kept at the tag `v2021-prototype` and its history is not rewritten, so every claim below can be checked against it.

Questions: `pcosta@gmail.com`.

## What was wrong, and what replaced it

[docs/MODERNIZATION.md](docs/MODERNIZATION.md) lists 22 defects in the 2021 code with file and line, and has one section per milestone with what changed, what was measured and what is still missing. The short version:

| In 2021 | Now | Evidence |
|---|---|---|
| A balance was a `float`. An account holding 0.30 that sent 0.10 was left with 0.19999999999999998. | Integer minor units and a currency code, in the database and in the API. | [Decision 1](docs/adr/0001-money-as-integer-minor-units.md); migrations `0004` to `0006` convert existing balances in three steps |
| A transfer was a `GET` that read two balances, checked one and wrote both, with no lock. Two transfers of 600 from an account holding 1,000 both succeeded. | A `POST` that locks the rows in primary-key order, checks and writes in one transaction, and is refused when the money is not there. | `accounts/tests/test_concurrency.py` runs the 2021 algorithm and the current one through the same forced interleavings |
| A balance was a number that code overwrote. Nothing said why it had its value. | The sum of immutable journal lines. An entry that does not balance cannot commit; a posted entry cannot be changed, only reversed. The database enforces both, whatever code writes to it. | [Decision 2](docs/adr/0002-where-the-ledger-rules-live.md); `accounts/tests/test_ledger.py` |
| A request repeated after a timeout moved the money twice. | An `Idempotency-Key` makes it take effect once. 16 simultaneous copies of one request produce one transfer. | [Decision 3](docs/adr/0003-the-idempotency-store.md); `accounts/tests/test_idempotency.py` |
| Every endpoint was public. | Token or session authentication. Posting and reversing are separate permissions. | `accounts/tests/test_api.py` |
| Lists returned every row. There was no way to read a transfer. | Cursor pagination everywhere. The journal can be searched by memo, account, amount and date, with an index the tests check is used. | MODERNIZATION section 8 |
| The secret key was in the repository. Django 1.11 had been out of support since 2020. | Settings from the environment; the app refuses to start without a key. Python 3.12, Django 5.2 LTS, PostgreSQL 16. | `financial_services/settings.py` |
| No CI, no container, tests on Django's runner. | 368 tests on pytest. CI runs lint, the formatter, a type check of the whole application, the deployment checklist with warnings as errors, a check that no migration blocks a table, a validation of the OpenAPI description and of the Kubernetes manifests, a dependency audit, the tests against PostgreSQL, an image build, and a load test that ends by checking the books. | `.github/workflows/ci.yml` |

The rebuild then went on past the 2021 feature set, one milestone per gap it had listed:

| Milestone | What it added | Decision record |
|---|---|---|
| 7 | Accounting periods and a close that the database enforces | [4](docs/adr/0004-periods-and-the-close.md) |
| 8 | Draft entries, approval as the posting event, separation of duties | [5](docs/adr/0005-approvals-and-separation-of-duties.md) |
| 9 | Bank reconciliation as a workflow of suggestions a person confirms | [6](docs/adr/0006-reconciliation-as-a-workflow.md) |
| 10 | Invoices, bills, payments and aging, tied to control accounts | [7](docs/adr/0007-receivables-payables-and-the-control-account.md) |
| 11 | Entities, intercompany transfers, currencies, revaluation, consolidation | [8](docs/adr/0008-entities-and-intercompany.md), [9](docs/adr/0009-currencies-revaluation-and-consolidation.md) |
| 12 | A database role that owns nothing, lock-free balances, overdraft limits, non-blocking migrations | [10](docs/adr/0010-hardening-the-database.md) |
| 13 | Metrics, tracing, error reporting, expiring tokens, rate limits, a hashed dependency lock | [11](docs/adr/0011-operating-the-service.md) |
| 14 | A load test with a verdict, Kubernetes manifests, a release procedure | [12](docs/adr/0012-proof-under-load-and-deployment.md) |

What it still is not: a product someone keeps their books in. It has never been deployed, it has no backup or restore, and each accounting feature is the minimum that makes the engineering point. [Section 20 of the modernization notes](docs/MODERNIZATION.md#20-what-remains) lists what remains.

## Run it

Requirements: Python 3.12, and Docker with Compose for PostgreSQL 16.

```
git clone https://github.com/pedraumcosta/financialapipy.git
cd financialapipy
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt

cp .env.example .env
set -a; source .env; set +a          # settings are read from the environment

docker compose up -d --wait db
python manage.py migrate
pytest
```

Then create a user, give it a token and start the server:
```
python manage.py createsuperuser
python manage.py drf_create_token <username>
python manage.py runserver
curl -H 'Authorization: Token <token>' http://localhost:8000/api/v1/accounts
```

`docker compose down` stops PostgreSQL; add `-v` to delete its data.

The checks CI runs, locally:
```
ruff check .
ruff format --check .
mypy
pip-audit --require-hashes -r requirements.lock
python manage.py spectacular --validate --fail-on-warn --file /tmp/openapi.yml
python manage.py makemigrations --check --dry-run
python manage.py check_migrations
pytest
```

### Under load
With the container setup running (next section) and a token whose user may post:
```
python loadtest/loadtest.py --token <token> --seconds 30
```
Thirty-two clients in four processes transfer between the same accounts, a quarter of the requests sent three times under one idempotency key. It prints throughput and latency, then reads every account back and fails unless the money is all there, nothing is below zero, the trial balance balances and no key moved money twice. Raise the rate limit for it: `THROTTLE_USER=100000000/min`.

### The API description and the admin
`GET /api/v1/schema` is the OpenAPI 3 description, generated from the views; `/api/v1/docs` shows it as a page (log in at `/admin/` first, since nothing is public). The Django admin lists accounts, journal entries with their lines, transfers and bank lines, read-only: every change goes through the API.

### Watching it run
- `GET /healthz`: 200 when the process can reach its database.
- `GET /metrics`: Prometheus metrics, with `Authorization: Bearer <METRICS_TOKEN>`. It does not exist unless that variable is set. Requests and latency by route, entries posted, refusals by code, database retries, failed tasks.
- Every response has `X-Request-ID`, and every log line the request caused carries it. Send your own and it is used.
- Set `OTEL_EXPORTER_OTLP_ENDPOINT` to send traces to an OpenTelemetry collector, and `SENTRY_DSN` to report unhandled exceptions. Both are off by default. Traces carry SQL without its values; error reports carry no request body, cookies or user details.

### Background tasks
One task exists: suggesting matches between imported bank lines and journal entries. A task that fails is retried and, if it keeps failing, listed in the admin under failed tasks; `python manage.py retry_failed_tasks` sends those again. A second task deletes expired idempotency keys once a day; it is sent by `celery -A financial_services beat`. With `CELERY_BROKER_URL` empty it runs inside the web process as soon as the import commits. To run it on a worker, start Redis with `docker compose up -d redis`, set the URL as shown in `.env.example`, and run `celery -A financial_services worker`.

### As a container
```
SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(50))')" docker compose --profile app up --build
```
This builds the image, runs the migrations once as the owner of the tables, and starts the web process (gunicorn, as a non-root user) and a Celery worker next to PostgreSQL and Redis. The image installs exactly what `requirements.lock` lists, by hash. After changing `requirements.txt`, regenerate it with `pip-compile --generate-hashes --strip-extras --output-file requirements.lock requirements.txt`. Web and worker connect to the database as a second role, set up by `python manage.py setup_app_role`, that can read and write rows and cannot truncate a table, change one, or drop a trigger. `GET /healthz` answers 200 when the process can reach its database.

With `DEBUG` off the application expects a TLS-terminating proxy in front of it: it redirects plain HTTP to HTTPS, sends HSTS and marks its cookies secure. Without a proxy, every path except `/healthz` answers with a redirect. To try the API directly, send the header the proxy would: `-H 'X-Forwarded-Proto: https'`.

`deploy/base/` has the same service as Kubernetes manifests, and [docs/RELEASE.md](docs/RELEASE.md) is the release and rollback procedure. Neither has been used against a cluster; CI validates the manifests.

Migrations are not run when the container starts, because several replicas would race. Run `python manage.py migrate` once per release. Statements wait at most `DB_LOCK_TIMEOUT_MS` for a lock, so a migration that cannot get its lock fails fast and does not queue traffic behind it; see section 9 of the modernization notes for which migrations here would need rewriting on a large, live table.

## API
Every amount is an integer in the minor unit of its currency (cents for USD), in a field named `*_minor`, next to a three-letter currency code. `"balance_minor": 65025, "currency": "USD"` is 650.25 dollars. The reasons are in [docs/adr/0001-money-as-integer-minor-units.md](docs/adr/0001-money-as-integer-minor-units.md).

### Authentication and permissions
Nothing is public. A program sends a token; the browsable API uses the Django session.
```
python manage.py createsuperuser
python manage.py drf_create_token <username>
curl -H 'Authorization: Token <token>' http://localhost:8000/api/v1/accounts
```
A token stops working 30 days after it was made (`TOKEN_TTL_DAYS`). `POST /api/v1/token/rotate`, made with a token, returns a new one and ends the old one.

A user may make 600 requests a minute (`THROTTLE_USER`); over that is 429 with `Retry-After`. An address that fails to authenticate 20 times in a minute is turned away with 429 for the rest of it.

Any authenticated user may read. Writing needs a Django permission, granted to a user or a group in the admin (`/admin/`):

| Permission | Allows |
|---|---|
| `accounts.post_entries` | Open, rename and delete accounts; post entries and transfers; import bank feeds |
| `accounts.reverse_entries` | Reverse a posted entry |
| `accounts.close_periods` | Create, close and reopen accounting periods |
| `accounts.prepare_entries` | Prepare draft entries, which post nothing |
| `accounts.approve_entries` | Approve or reject drafts prepared by someone else |
| `accounts.manage_account_access` | Restrict an account and choose who may post to it |
| `accounts.reconcile` | Confirm, reject and create matches between bank lines and entries |
| `accounts.manage_entities` | Create entities and move money between them |

A superuser has all of them. `post_entries` posts without an approval; to make approval mandatory, grant `prepare_entries` and `approve_entries` and withhold it.

Two rules hold whatever permissions a user has: nobody approves a draft they prepared, and nobody reverses an entry they posted or prepared (403 `self_approval`, `self_reversal`). No credentials is 401; a user without the permission is 403.

### Endpoints
A trailing slash is optional on every path.

| Method | Path | Body or query | Success | Refused with |
|---|---|---|---|---|
| GET | `/api/v1/accounts` | | 200, a page of accounts | |
| POST | `/api/v1/accounts` | `name`; optional `balance_minor` (opening balance, default 0), `currency` (default `USD`), `type` (default `asset`), `code` (unique in its entity), `entity` (default: the main one), `overdraft_limit_minor` (default 0) and `balance_derived` | 201, the account | 400, 404, 409 |
| GET | `/api/v1/accounts/<id>` | | 200, the account | 404 |
| PUT | `/api/v1/accounts/<id>` | `name`, optional `overdraft_limit_minor` | 200, the account | 400, 404, 409 |
| DELETE | `/api/v1/accounts/<id>` | | 204 | 404, 409 |
| GET | `/api/v1/accounts/<id>/bank-transactions` | optional query `state` (`unmatched`, `suggested`, `confirmed`) | 200, a page of bank lines | 404 |
| POST | `/api/v1/accounts/<id>/bank-transactions` | `transactions`: a list of `posted_on`, `amount_minor` (signed), optional `external_id` and `description` | 200, counts of new, corrected and duplicate lines | 400, 404, 422 |
| POST | `/api/v1/accounts/<id>/bank-transactions/<line>/post` | `account` (the other side), optional `memo`, `entry_date` | 201, the entry and the match | 403, 404, 409 |
| POST | `/api/v1/accounts/<id>/suggest-matches` | | 200, the number suggested | 404, 422 |
| GET | `/api/v1/bank-matches`, `/api/v1/bank-matches/<id>` | optional query `account`, `status` | 200 | 404 |
| POST | `/api/v1/bank-matches` | `account`, `bank_transactions`, `entries` | 201, a confirmed match | 404, 409, 422 |
| POST | `/api/v1/bank-matches/<id>/confirm`, `/reject` | optional `note` on reject | 200, the match | 404, 409 |
| GET | `/api/v1/transfers`, `/api/v1/transfers/<id>` | | 200 | 404 |
| POST | `/api/v1/transfers` | `from_account`, `to_account`, `amount_minor` | 201, the transfer | 400, 404, 409, 422 |
| GET | `/api/v1/entries` | search filters, below | 200, a page of entries with their lines | 400 |
| GET | `/api/v1/entries/<id>` | | 200, the entry | 404 |
| POST | `/api/v1/entries` | `memo`, `lines` (each `account` and `debit_minor` or `credit_minor`), optional `entry_date` | 201, the entry | 400, 404, 409, 422 |
| POST | `/api/v1/entries/<id>/reversal` | optional `memo` | 201, the reversing entry | 404, 409 |
| POST | `/api/v1/accounts/<id>/close`, `/reopen` | | 200, the account | 404, 409 |
| GET | `/api/v1/drafts`, `/api/v1/drafts/<id>` | optional query `status` | 200 | 404 |
| POST | `/api/v1/drafts` | as for an entry | 201, the draft | 400, 403, 404, 422 |
| POST | `/api/v1/drafts/<id>/approve` | optional `entry_date`, `note` | 200, the draft, with the posted `entry` | 403, 404, 409 |
| POST | `/api/v1/drafts/<id>/reject`, `/withdraw` | optional `note` | 200, the draft | 403, 404, 409 |
| GET, PUT | `/api/v1/accounts/<id>/access` | `restricted`, `users` | 200 | 404 |
| GET | `/api/v1/periods`, `/api/v1/periods/<id>` | | 200 | 404 |
| POST | `/api/v1/periods` | `name`, `start_date`, `end_date` | 201, the period | 400, 409, 422 |
| POST | `/api/v1/periods/<id>/close` | optional `transfer_income` (default false) | 200, the period | 404, 409 |
| POST | `/api/v1/periods/<id>/reopen` | | 200, the period | 404, 409 |
| GET, POST | `/api/v1/parties` | `kind` (`customer` or `vendor`), `name` | 200, 201 | 400 |
| GET | `/api/v1/invoices`, `/api/v1/invoices/<id>` | optional query `kind`, `status`, `party` | 200 | 404 |
| POST | `/api/v1/invoices` | `kind` (`receivable` or `payable`), `party`, `lines` (each `description`, `account`, `amount_minor`), optional `reference`, `issued_on`, `due_on`, `currency` | 201, a draft | 400, 404, 422 |
| POST | `/api/v1/invoices/<id>/issue`, `/void` | optional `entry_date` on void | 200, the document | 404, 409 |
| GET | `/api/v1/payments`, `/api/v1/payments/<id>` | | 200 | 404 |
| POST | `/api/v1/payments` | `kind`, `party`, `bank_account`, `amount_minor`, `applications` (each `invoice`, `amount_minor`), optional `paid_on` | 201, the payment | 400, 404, 409, 422 |
| POST | `/api/v1/payments/<id>/void` | optional `entry_date` | 200, the payment | 404, 409 |
| GET | `/api/v1/aging` | optional query `kind` (default `receivable`), `as_of` | 200, outstanding per party by days past due | 400 |
| GET, POST | `/api/v1/entities` | `code`, `name`, optional `base_currency`, `parent` | 200, 201 | 400, 404 |
| POST | `/api/v1/transfers/intercompany` | `from_account`, `to_account`, `amount_minor` | 201, the transfer | 400, 404, 409, 422 |
| GET, POST | `/api/v1/currencies` | `code`, optional `name`, `exponent` | 200 | 400 |
| GET, POST | `/api/v1/exchange-rates` | `from_currency`, `to_currency`, `as_of`, `rate` | 200 | 400 |
| POST | `/api/v1/exchanges` | `from_account`, `to_account`, `from_amount_minor`, `to_amount_minor` | 201, the entry | 400, 404, 409, 422 |
| POST | `/api/v1/entities/<id>/revalue` | optional `as_of` | 200, the entry posted or `null` | 404, 422 |
| GET | `/api/v1/entities/<id>/consolidation` | optional query `as_of`, `currency` | 200, the group as one | 404, 422 |
| GET | `/api/v1/trial-balance` | optional query `as_of=YYYY-MM-DD`, `entity` | 200, debits and credits per account | 400 |

There is no `PUT`, `PATCH` or `DELETE` on an entry or a transfer. The journal is append-only, in the API and in the database; a mistake is corrected with a reversal.

### Lists and paging
Every list answers with one page:
```
{"next": "http://localhost:8000/api/v1/entries?cursor=cD0xMjM0", "previous": null, "results": [...]}
```
Follow `next` until it is `null`. `page_size` sets the size of a page (default 50, at most 200). Accounts are listed oldest first; transfers, entries and bank lines newest first. Paging is by cursor, not by page number: a page costs the same however deep it is, and rows added while you page are never repeated or skipped. There is no total count.

### Accounts
```
{"id": 1, "entity": 1, "code": null, "name": "Casper", "type": "asset", "balance_minor": 100000, "currency": "USD", "counterparty": null, "restricted": false, "closed_at": null, "created_at": "2026-12-05T00:13:02.525337Z", "updated_at": "2026-12-05T00:13:02.525347Z"}
```
The balance of an account is the sum of its lines in the journal, and it changes only when an entry is posted. An opening balance is itself an entry, against the equity account `OPENING-<currency>`, which the API creates when it is first needed. `type` is one of `asset`, `liability`, `equity`, `revenue` and `expense`. `PUT` changes the name and, if given, the overdraft limit: how far below zero the account may go (409 `overdraft_in_use` if it is already further). An account opened with `balance_derived` keeps no balance on its row: `balance_minor` is worked out from its lines when read, and postings to it never wait for each other; it is for busy revenue, expense and equity accounts, and cannot be refused an overdraft. `DELETE` is refused with 409 while the account holds money (`account_not_empty`) or appears in the journal (`account_has_history`).

### Transfers and entries
A transfer moves `amount_minor` from one asset account to another, as one journal entry: a debit to the destination and a credit to the source. `entry` in the response is the id of that entry:
```
curl -X POST http://localhost:8000/api/v1/transfers \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' \
     -d '{"from_account": 1, "to_account": 2, "amount_minor": 2500}'
```
```
{"id": 1, "from_account": 1, "to_account": 2, "amount_minor": 2500, "currency": "USD", "entry": 3, "created_at": "2026-12-05T00:13:02.564016Z"}
```

Any other movement is posted as an entry. Its debits must equal its credits (within each entity, in the entity's base currency, when it spans more than one):
```
curl -X POST http://localhost:8000/api/v1/entries \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' \
     -d '{"memo": "December rent", "entry_date": "2026-12-01", "lines": [{"account": 7, "debit_minor": 90000}, {"account": 1, "credit_minor": 90000}]}'
```
```
{"id": 4, "entry_date": "2026-12-01", "memo": "December rent", "posted_at": "2026-12-09T20:41:10.104512Z", "posted_by": 1, "reverses": null, "reversed_by": null,
 "lines": [{"id": 7, "account": 7, "debit_minor": 90000, "credit_minor": 0, "currency": "USD"}, {"id": 8, "account": 1, "debit_minor": 0, "credit_minor": 90000, "currency": "USD"}]}
```
`posted_by` is the id of the user who posted an entry; it is `null` on entries made by a migration. 

`POST /api/v1/entries/4/reversal` posts the same lines with the sides swapped. The new entry has `"reverses": 4`, and entry 4 then shows the new id in `reversed_by`. An entry is reversed at most once.

### Drafts and approval
A draft is an entry that is not in the journal: it moves nothing and shows in no balance. One user prepares it and another approves it, and the approval is what posts it.
```
curl -X POST http://localhost:8000/api/v1/drafts \
     -H 'Authorization: Token <preparer token>' -H 'Content-Type: application/json' \
     -d '{"memo": "Supplier payment", "lines": [{"account": 2, "debit_minor": 10000}, {"account": 1, "credit_minor": 10000}]}'
curl -X POST http://localhost:8000/api/v1/drafts/1/approve -H 'Authorization: Token <approver token>'
```
`GET /api/v1/drafts?status=pending` is the approver's queue. The ledger's rules are checked at the approval, against the accounts as they are then, so a draft can be refused for a balance that fell or a period that closed while it waited; it then stays pending. For a closed period the approver can send another `entry_date`. The posted entry has `posted_by` (the approver) and `prepared_by`. The design is in [docs/adr/0005-approvals-and-separation-of-duties.md](docs/adr/0005-approvals-and-separation-of-duties.md).

An account can be restricted to named users with `PUT /api/v1/accounts/<id>/access` and `{"restricted": true, "users": [3, 4]}`. Anyone else who posts a line to it, by any route, gets 403 `account_forbidden`.

### Entities
An entity is one set of books: a company, a subsidiary. Every account belongs to one; an account that names none joins the main entity, `MAIN`. Each entity has its own account codes, its own opening-balance, retained-earnings and control accounts, and its own invoice numbers.

An entry must balance within each entity it touches, so an ordinary transfer between accounts of two entities is refused (422 `different_entities`). Money between entities moves with an intercompany transfer:
```
curl -X POST http://localhost:8000/api/v1/transfers/intercompany \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' \
     -d '{"from_account": 1, "to_account": 12, "amount_minor": 5000}'
```
It posts one entry of four lines. Besides the two bank accounts, each entity gets a line on its intercompany account for the other (`IC-<code>-<currency>`), which holds what the other owes it: after the transfer above one reads 5,000 and its mirror -5,000. `GET /api/v1/trial-balance?entity=2` reports one entity. The design is in [docs/adr/0008-entities-and-intercompany.md](docs/adr/0008-entities-and-intercompany.md).

### Currencies
An entity keeps its books in its base currency. An account can be in another. Each line of an entry then has two amounts: `debit_minor` or `credit_minor`, in the account's currency, and `debit_base` or `credit_base`, what that was worth in the entity's base currency. An entry must balance in base amounts.

Rates are stored with the date they apply from, and the rate of a date is the latest one on or before it:
```
curl -X POST http://localhost:8000/api/v1/exchange-rates \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' \
     -d '{"from_currency": "EUR", "to_currency": "USD", "as_of": "2026-01-01", "rate": "1.10"}'
```
With no rate for a currency, an entry that needs one is refused (422 `rate_not_found`). Currencies have two decimal places unless ISO 4217 says otherwise (the yen has none) or `POST /api/v1/currencies` sets `exponent`.

- **Exchange** money between two accounts of an entity: `POST /api/v1/exchanges` with the amount that leaves one and the amount that arrives in the other.
- **Revalue** an entity's foreign balances at the rate of a date: `POST /api/v1/entities/<id>/revalue`. One entry adjusts what each is worth in the base currency against `FX-GAIN` or `FX-LOSS`. The balances themselves do not change.
- **Consolidate** an entity and its subsidiaries: `GET /api/v1/entities/<id>/consolidation?currency=USD`. A report in one currency, with what the group's members owe each other removed, and the translation adjustment on its own line.

The design is in [docs/adr/0009-currencies-revaluation-and-consolidation.md](docs/adr/0009-currencies-revaluation-and-consolidation.md).

### Invoices, bills and payments
An invoice to a customer is a document of kind `receivable`; a bill from a vendor is `payable`. A draft posts nothing. Issuing it dates it, gives an invoice the next number (numbers have no gaps) and posts its entry: a receivable debits `AR-<currency>` and credits the revenue account of each line.
```
curl -X POST http://localhost:8000/api/v1/invoices \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' \
     -d '{"kind": "receivable", "party": 1, "lines": [{"description": "Licences", "account": 8, "amount_minor": 30000}]}'
curl -X POST -H 'Authorization: Token <token>' http://localhost:8000/api/v1/invoices/1/issue
```
A payment names the documents it pays. The applied amounts must add up to the payment, and none may exceed what its document still owes:
```
curl -X POST http://localhost:8000/api/v1/payments \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' \
     -d '{"kind": "receivable", "party": 1, "bank_account": 1, "amount_minor": 10000, "applications": [{"invoice": 1, "amount_minor": 10000}]}'
```
`GET /api/v1/aging` lists what each party owes in five columns: `current` (not yet due), `days_1_30`, `days_31_60`, `days_61_90` and `days_over_90`. An issued document is never edited: it is paid, or voided, which reverses its entry. Voiding a payment reopens what it paid. Nobody posts to `AR-` or `AP-` accounts by hand, so their balance always equals what the open documents add up to; `python manage.py verify_ledger` checks it. The design is in [docs/adr/0007-receivables-payables-and-the-control-account.md](docs/adr/0007-receivables-payables-and-the-control-account.md).

### Periods and the close
A period is a span of dates. While it is open, entries can be dated inside it. Once it is closed they cannot: the API answers 409 `period_closed`, and the database refuses the row whatever wrote it. Days that belong to no period are open.
```
curl -X POST http://localhost:8000/api/v1/periods \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' \
     -d '{"name": "November 2026", "start_date": "2026-11-01", "end_date": "2026-11-30"}'
curl -X POST http://localhost:8000/api/v1/periods/1/close -H 'Authorization: Token <token>'
```
A mistake in a closed period is corrected in an open one: a reversal is dated today, so the closed period stays as it was reported. With `{"transfer_income": true}` the close first posts the year-end entry, which brings revenue and expense accounts to zero and puts the result in `RETAINED-<currency>`. Reopening a period reverses that entry. The design is in [docs/adr/0004-periods-and-the-close.md](docs/adr/0004-periods-and-the-close.md).

An account whose balance is zero can be closed with `POST /api/v1/accounts/<id>/close`. It keeps its history, stays in the trial balance and takes no new lines (409 `account_closed`).

### Searching the journal
`GET /api/v1/entries` takes these filters. All are optional and combine with AND:

| Query | Keeps entries |
|---|---|
| `q` | whose memo contains this text, in any case. At least three characters. |
| `account` | with a line on this account |
| `amount_min`, `amount_max` | with a line for an amount in this range, in minor units |
| `date_from`, `date_to` | dated in this range, inclusive |
| `account_name` | with a line on an account whose name or code contains this text |
| `bank_description` | matched to a bank line whose description contains this text |

`account`, `account_name` and the amount range apply to the same line: `account=7&amount_min=90000` means "a line on account 7 for at least 900.00". An entry is returned once however many of its lines match.
```
curl -H 'Authorization: Token <token>' 'http://localhost:8000/api/v1/entries?q=rent&date_from=2026-12-01&amount_min=50000'
```

### Repeating a request safely
`POST` on accounts, transfers, entries and reversals accepts an `Idempotency-Key` header of up to 255 characters. Send the same key when you repeat a request and it takes effect once:
```
curl -X POST http://localhost:8000/api/v1/transfers \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' -H 'Idempotency-Key: 7f9c2e6a' \
     -d '{"from_account": 1, "to_account": 2, "amount_minor": 2500}'
```
The repeat gets the stored response with the header `Idempotent-Replayed: true`. A key belongs to the user who sent it and is remembered for 48 hours. The design is in [docs/adr/0003-the-idempotency-store.md](docs/adr/0003-the-idempotency-store.md).

### Bank feeds and reconciliation
A bank feed is imported per bank account. The bank's own id for each line is the duplicate check, so sending a file again is safe:
```
curl -X POST http://localhost:8000/api/v1/accounts/1/bank-transactions \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' \
     -d '{"transactions": [{"external_id": "b-881", "posted_on": "2026-12-09", "amount_minor": -2500, "description": "Wire out"}]}'
```
```
{"received": 1, "imported": 1, "corrected": 0, "duplicates": 0}
```
A line sent again with the same id and different content is a correction by the bank: the stored line is updated and its earlier content kept. A feed with no ids can omit `external_id`; an id is then derived from each line's content.

After the import commits, a background task suggests matches: for each bank line, an entry on that account for the same amount within three days, or two or three entries that add up to it. Nothing is matched until a person with `accounts.reconcile` confirms it:
```
curl -H 'Authorization: Token <token>' 'http://localhost:8000/api/v1/bank-matches?account=1&status=suggested'
curl -X POST -H 'Authorization: Token <token>' http://localhost:8000/api/v1/bank-matches/5/confirm
```
`reject` discards a suggestion, or undoes a confirmed match; the same suggestion is not made twice. `POST /api/v1/bank-matches` matches by hand any bank lines and entries whose amounts agree. Each bank line in the list shows its `state` and its `match`.

A bank line with no entry, such as a bank fee, can be turned into one: `POST /api/v1/accounts/1/bank-transactions/7/post` with `{"account": 9}` posts the entry (the bank account on one side, account 9 on the other) and matches the two. The design is in [docs/adr/0006-reconciliation-as-a-workflow.md](docs/adr/0006-reconciliation-as-a-workflow.md).

### Refusals
A request that a rule refuses gets a body with a `code` and a `detail`, for example `{"code": "insufficient_funds", "detail": "Account 1 does not hold 99999999."}`:

| Status | `code` | Meaning |
|---|---|---|
| 400 | | The body or the query could not be read as a request. The response lists the fields at fault. |
| 400 | `invalid_idempotency_key` | The `Idempotency-Key` header is empty or longer than 255 characters. |
| 401 | | No credentials, or a token that is not valid or has expired. |
| 429 | | Too many requests from this user, or too many failed authentications from this address. `Retry-After` says how long to wait. |
| 403 | | The user lacks the permission. |
| 404 | `account_not_found`, `entry_not_found`, `period_not_found`, `entity_not_found` | An account, entry, period or entity in the URL or the body does not exist. |
| 409 | `account_code_taken` | The entity already has an account with that code. |
| 409 | `overdraft_in_use` | The overdraft limit cannot go below what the account is already overdrawn by. |
| 422 | `invalid_account` | An asset or liability account was asked to keep no balance on its row. |
| 422 | `different_entities`, `same_entity` | A transfer was asked across entities, or an intercompany transfer within one. |
| 422 | `rate_not_found` | An amount had to be converted and no exchange rate is stored for the date. |
| 422 | `invalid_exchange` | An exchange between accounts in one currency, or of two entities, or of nothing. |
| 503 | `busy` | The database asked for a retry: a lock was not free in time, or two requests conflicted. Nothing was written; send the request again after `Retry-After`. |
| 409 | `insufficient_funds` | The entry would take an account below zero, or below its overdraft limit. |
| 409 | `account_not_empty`, `account_has_history` | The account cannot be deleted in its current state. |
| 409 | `entry_already_reversed` | The entry has a reversal already. |
| 403 | `self_approval`, `self_reversal`, `not_the_preparer` | The request is refused because of who is making it. |
| 403 | `account_forbidden` | A line names a restricted account the user may not post to. |
| 404 | `draft_not_found`, `match_not_found`, `bank_line_not_found`, `party_not_found`, `invoice_not_found`, `payment_not_found` | The thing named does not exist. |
| 409 | `invoice_not_draft`, `invoice_not_open`, `invoice_has_payments` | The document is not in a state that allows the request. |
| 409 | `payment_exceeds_invoice`, `payment_already_voided` | The payment cannot be applied or voided as asked. |
| 422 | `invalid_invoice`, `invalid_payment` | The document or the payment contradicts itself: wrong kind of party or account, amounts that do not add up. |
| 409 | `match_conflict` | A bank line or an entry is already in another match. |
| 409 | `match_already_decided` | The match was already confirmed or rejected. |
| 422 | `match_does_not_balance` | The bank lines and the entries of a match do not add up to the same amount. |
| 409 | `draft_already_decided` | The draft was already approved, rejected or withdrawn. |
| 409 | `period_closed` | The entry is dated inside a closed accounting period. |
| 409 | `period_already_closed`, `period_not_closed`, `period_overlaps` | The period cannot be closed, reopened or created as asked. |
| 409 | `account_closed` | A line names an account that has been closed. |
| 422 | `invalid_period` | The period ends before it starts. |
| 409 | `idempotency_key_in_use` | A request with this key is still being processed. |
| 422 | `invalid_amount` | `amount_minor` is not a positive integer. |
| 422 | `same_account` | `from_account` and `to_account` are the same account. |
| 422 | `currency_mismatch` | The two accounts of a transfer are in different currencies; use an exchange. |
| 422 | `not_an_asset_account` | A transfer names an account that is not an asset account. |
| 422 | `not_a_bank_account` | A bank feed was sent for an account that is not an asset account. |
| 422 | `invalid_entry` | An entry has fewer than two lines, or a line that is not exactly one of debit and credit. |
| 422 | `unbalanced_entry` | The debits and credits of an entry are not equal within each entity, in its base currency. |
| 422 | `idempotency_key_reused` | This key was already used for a different request. |

The trial balance lists, for every account, the total of its debit lines and of its credit lines, with a total per currency. `balanced` is true when debits equal credits in every currency, which the database guarantees for anything posted through it:
```
{"as_of": null, "balanced": true,
 "totals": [{"currency": "USD", "debit_minor": 102500, "credit_minor": 102500}],
 "accounts": [{"id": 1, "code": null, "name": "Casper", "type": "asset", "currency": "USD", "debit_minor": 100000, "credit_minor": 2500}, ...]}
```

`python manage.py verify_ledger` checks that every stored balance equals the sum of its lines.

The 2021 route `GET /api/v1/transfer/<from>/<to>/<amount>` is gone.

## Limitations
- It has never been deployed. The manifests are validated, not applied, and there is no backup or restore.
- The accounting features are each a minimum: no fiscal calendar, one-step approval, no tax or credit notes, a simple matcher, a consolidation without minority interests.
- Entities share users, permissions and accounting periods; reading is not restricted by entity or account.
- Exchange rates are entered by hand.
- Tokens are one per user, without scopes. The limit on failed authentication is per address.
- Metrics, traces and error reports exist; nothing alerts on them.
- Without an `Idempotency-Key`, a request that is sent twice is executed twice.

The full list is [section 20 of the modernization notes](docs/MODERNIZATION.md#20-what-remains).

## History
- [docs/MODERNIZATION.md](docs/MODERNIZATION.md): the defects of 2021, and one section per milestone.
- [docs/adr/](docs/adr/): the twelve decision records, each with the alternative that was not taken.
- [docs/RELEASE.md](docs/RELEASE.md): how a release goes out and how to go back.
- [docs/DESIGN_NOTES_2021.md](docs/DESIGN_NOTES_2021.md): the design essay that was this README in 2021, unchanged.
