# Financial API Documentation

This API is a prototype to provide financial services for the back-office of an institution. The design, development and roadmap is intended to demonstrate a software development rationale based on best practices.

Questions to this works should be sent to `pcosta@gmail.com`.

## State of this repo

This repository is a prototype written in 2021 on Django 1.11 and MySQL. That version is kept at the tag `v2021-prototype`. It is being rebuilt in December 2026, one milestone at a time. [docs/MODERNIZATION.md](docs/MODERNIZATION.md) lists what was wrong with the 2021 code, what replaced it, what was measured and what is still missing.

Milestones 1 to 4 are done. The code runs on Python 3.12, Django 5.2 LTS and PostgreSQL 16, money is stored as integer minor units, and a transfer is atomic, safe under concurrency and recorded. Since milestone 2 every balance is the sum of the lines of a double-entry journal that the database keeps balanced and append-only. Since milestone 3 a repeated request with an `Idempotency-Key` has one effect, and a bank feed can be imported twice without storing a line twice. Since milestone 4 the API requires authentication, separates the permission to post from the permission to reverse, pages every list by cursor and searches the journal. It is not packaged for deployment yet.

# Build and Development

### Requirements
1. Python 3.12
2. Docker with Compose, which runs PostgreSQL 16
3. Django 5.2 LTS, Django Rest Framework 3.18 and psycopg 3, installed from `requirements.txt`

### Build
1. Clone git repository
```
git clone https://github.com/pedraumcosta/financialapipy.git
cd financialapipy
```

2. Create a virtual environment and install the pinned dependencies
```
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
```

3. Load the settings into the shell. They are read from environment variables, which `.env.example` lists; `.env` is ignored by git.
```
cp .env.example .env
set -a; source .env; set +a
```

4. Start PostgreSQL and create the tables
```
docker compose up -d --wait db
python manage.py migrate
```
Background tasks run inside the web process unless `CELERY_BROKER_URL` is set. To run them on a worker, start Redis with `docker compose up -d redis`, set the URL as shown in `.env.example`, and run `celery -A financial_services worker`.

5. Run the tests
```
pytest
```

### Run
1. Run django server to use the service.
```
python manage.py runserver
```
2. Create a user and a token, then call the API (see Authentication below)
```
python manage.py createsuperuser
python manage.py drf_create_token <username>
```
3. Stop PostgreSQL when you are done. Add `-v` to delete its data as well.
```
docker compose down
```

### API
Every amount is an integer in the minor unit of its currency (cents for USD), in a field named `*_minor`, next to a three-letter currency code. `"balance_minor": 65025, "currency": "USD"` is 650.25 dollars. The reasons are in [docs/adr/0001-money-as-integer-minor-units.md](docs/adr/0001-money-as-integer-minor-units.md).

#### Authentication and permissions
Nothing is public. A program sends a token; the browsable API uses the Django session.
```
python manage.py createsuperuser
python manage.py drf_create_token <username>
curl -H 'Authorization: Token <token>' http://localhost:8000/api/v1/accounts
```
Any authenticated user may read. Writing needs a Django permission, granted to a user or a group in the admin (`/admin/`):

| Permission | Allows |
|---|---|
| `accounts.post_entries` | Open, rename and delete accounts; post entries and transfers; import bank feeds |
| `accounts.reverse_entries` | Reverse a posted entry |

A superuser has both. No credentials is 401; a user without the permission is 403.

#### Endpoints
A trailing slash is optional on every path.

| Method | Path | Body or query | Success | Refused with |
|---|---|---|---|---|
| GET | `/api/v1/accounts` | | 200, a page of accounts | |
| POST | `/api/v1/accounts` | `name`; optional `balance_minor` (opening balance, default 0), `currency` (default `USD`), `type` (default `asset`) and `code` (unique) | 201, the account | 400 |
| GET | `/api/v1/accounts/<id>` | | 200, the account | 404 |
| PUT | `/api/v1/accounts/<id>` | `name` | 200, the account | 400, 404 |
| DELETE | `/api/v1/accounts/<id>` | | 204 | 404, 409 |
| GET | `/api/v1/accounts/<id>/bank-transactions` | optional query `matched=true` or `false` | 200, a page of bank lines | 404 |
| POST | `/api/v1/accounts/<id>/bank-transactions` | `transactions`: a list of `external_id`, `posted_on`, `amount_minor` (signed), optional `description` | 200, counts of new and duplicate lines | 400, 404, 422 |
| GET | `/api/v1/transfers`, `/api/v1/transfers/<id>` | | 200 | 404 |
| POST | `/api/v1/transfers` | `from_account`, `to_account`, `amount_minor` | 201, the transfer | 400, 404, 409, 422 |
| GET | `/api/v1/entries` | search filters, below | 200, a page of entries with their lines | 400 |
| GET | `/api/v1/entries/<id>` | | 200, the entry | 404 |
| POST | `/api/v1/entries` | `memo`, `lines` (each `account` and `debit_minor` or `credit_minor`), optional `entry_date` | 201, the entry | 400, 404, 409, 422 |
| POST | `/api/v1/entries/<id>/reversal` | optional `memo` | 201, the reversing entry | 404, 409 |
| GET | `/api/v1/trial-balance` | optional query `as_of=YYYY-MM-DD` | 200, debits and credits per account | 400 |

There is no `PUT`, `PATCH` or `DELETE` on an entry or a transfer. The journal is append-only, in the API and in the database; a mistake is corrected with a reversal.

#### Lists and paging
Every list answers with one page:
```
{"next": "http://localhost:8000/api/v1/entries?cursor=cD0xMjM0", "previous": null, "results": [...]}
```
Follow `next` until it is `null`. `page_size` sets the size of a page (default 50, at most 200). Accounts are listed oldest first; transfers, entries and bank lines newest first. Paging is by cursor, not by page number: a page costs the same however deep it is, and rows added while you page are never repeated or skipped. There is no total count.

#### Accounts
```
{"id": 1, "code": null, "name": "Casper", "type": "asset", "balance_minor": 100000, "currency": "USD", "created_at": "2026-12-05T00:13:02.525337Z", "updated_at": "2026-12-05T00:13:02.525347Z"}
```
The balance of an account is the sum of its lines in the journal, and it changes only when an entry is posted. An opening balance is itself an entry, against the equity account `OPENING-<currency>`, which the API creates when it is first needed. `type` is one of `asset`, `liability`, `equity`, `revenue` and `expense`. `PUT` changes the name and ignores every other field. `DELETE` is refused with 409 while the account holds money (`account_not_empty`) or appears in the journal (`account_has_history`).

#### Transfers and entries
A transfer moves `amount_minor` from one asset account to another, as one journal entry: a debit to the destination and a credit to the source. `entry` in the response is the id of that entry:
```
curl -X POST http://localhost:8000/api/v1/transfers \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' \
     -d '{"from_account": 1, "to_account": 2, "amount_minor": 2500}'
```
```
{"id": 1, "from_account": 1, "to_account": 2, "amount_minor": 2500, "currency": "USD", "entry": 3, "created_at": "2026-12-05T00:13:02.564016Z"}
```

Any other movement is posted as an entry. Its debits must equal its credits in each currency:
```
curl -X POST http://localhost:8000/api/v1/entries \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' \
     -d '{"memo": "December rent", "entry_date": "2026-12-01", "lines": [{"account": 7, "debit_minor": 90000}, {"account": 1, "credit_minor": 90000}]}'
```
```
{"id": 4, "entry_date": "2026-12-01", "memo": "December rent", "posted_at": "2026-12-09T20:41:10.104512Z", "reverses": null, "reversed_by": null,
 "lines": [{"id": 7, "account": 7, "debit_minor": 90000, "credit_minor": 0, "currency": "USD"}, {"id": 8, "account": 1, "debit_minor": 0, "credit_minor": 90000, "currency": "USD"}]}
```
`POST /api/v1/entries/4/reversal` posts the same lines with the sides swapped. The new entry has `"reverses": 4`, and entry 4 then shows the new id in `reversed_by`. An entry is reversed at most once.

#### Searching the journal
`GET /api/v1/entries` takes these filters. All are optional and combine with AND:

| Query | Keeps entries |
|---|---|
| `q` | whose memo contains this text, in any case. At least three characters. |
| `account` | with a line on this account |
| `amount_min`, `amount_max` | with a line for an amount in this range, in minor units |
| `date_from`, `date_to` | dated in this range, inclusive |

`account` and the amount range apply to the same line: `account=7&amount_min=90000` means "a line on account 7 for at least 900.00". An entry is returned once however many of its lines match.
```
curl -H 'Authorization: Token <token>' 'http://localhost:8000/api/v1/entries?q=rent&date_from=2026-12-01&amount_min=50000'
```

#### Repeating a request safely
`POST` on accounts, transfers, entries and reversals accepts an `Idempotency-Key` header of up to 255 characters. Send the same key when you repeat a request and it takes effect once:
```
curl -X POST http://localhost:8000/api/v1/transfers \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' -H 'Idempotency-Key: 7f9c2e6a' \
     -d '{"from_account": 1, "to_account": 2, "amount_minor": 2500}'
```
The repeat gets the stored response with the header `Idempotent-Replayed: true`. A key belongs to the user who sent it and is remembered for 48 hours. The design is in [docs/adr/0003-the-idempotency-store.md](docs/adr/0003-the-idempotency-store.md).

#### Bank feeds
A bank feed is imported per bank account. The bank's own id for each line is the duplicate check, so sending a file again is safe:
```
curl -X POST http://localhost:8000/api/v1/accounts/1/bank-transactions \
     -H 'Authorization: Token <token>' -H 'Content-Type: application/json' \
     -d '{"transactions": [{"external_id": "b-881", "posted_on": "2026-12-09", "amount_minor": -2500, "description": "Wire out"}]}'
```
```
{"received": 1, "imported": 1, "duplicates": 0}
```
After the import commits, a background task matches each new line to a journal entry on that account with the same amount, dated within three days. `GET` on the same path lists the lines; `matched_entry` is the entry a line was matched to, or `null`.

#### Refusals
A request that a rule refuses gets a body with a `code` and a `detail`, for example `{"code": "insufficient_funds", "detail": "Account 1 does not hold 99999999."}`:

| Status | `code` | Meaning |
|---|---|---|
| 400 | | The body or the query could not be read as a request. The response lists the fields at fault. |
| 400 | `invalid_idempotency_key` | The `Idempotency-Key` header is empty or longer than 255 characters. |
| 401 | | No credentials, or a token that is not valid. |
| 403 | | The user lacks the permission. |
| 404 | `account_not_found`, `entry_not_found` | An account or entry in the URL or the body does not exist. |
| 409 | `insufficient_funds` | The entry would take an account below zero. |
| 409 | `account_not_empty`, `account_has_history` | The account cannot be deleted in its current state. |
| 409 | `entry_already_reversed` | The entry has a reversal already. |
| 409 | `idempotency_key_in_use` | A request with this key is still being processed. |
| 422 | `invalid_amount` | `amount_minor` is not a positive integer. |
| 422 | `same_account` | `from_account` and `to_account` are the same account. |
| 422 | `currency_mismatch` | The two accounts are in different currencies. |
| 422 | `not_an_asset_account` | A transfer names an account that is not an asset account. |
| 422 | `not_a_bank_account` | A bank feed was sent for an account that is not an asset account. |
| 422 | `invalid_entry` | An entry has fewer than two lines, or a line that is not exactly one of debit and credit. |
| 422 | `unbalanced_entry` | The debits and credits of an entry are not equal in each currency. |
| 422 | `idempotency_key_reused` | This key was already used for a different request. |

The trial balance lists, for every account, the total of its debit lines and of its credit lines, with a total per currency. `balanced` is true when debits equal credits in every currency, which the database guarantees for anything posted through it:
```
{"as_of": null, "balanced": true,
 "totals": [{"currency": "USD", "debit_minor": 102500, "credit_minor": 102500}],
 "accounts": [{"id": 1, "code": null, "name": "Casper", "type": "asset", "currency": "USD", "debit_minor": 100000, "credit_minor": 2500}, ...]}
```

`python manage.py verify_ledger` checks that every stored balance equals the sum of its lines.

The 2021 route `GET /api/v1/transfer/<from>/<to>/<amount>` is gone.

### Current version issues and limitations
- No accounting periods: an entry can be posted with any date, and nothing is ever closed.
- Permissions are global: a user who may post may post to every account. There are no tenants or entities.
- No machine-readable API description (OpenAPI); this README is the reference.
- Without an `Idempotency-Key`, a request that is sent twice is executed twice.
- The API uses the database PK as the account identifier.
- Not packaged for deployment yet (milestone 5).

The full list, with the milestone that addresses each item, is in [docs/MODERNIZATION.md](docs/MODERNIZATION.md).

# 2021 design notes

This is the design essay written with the 2021 prototype. It is kept as it was, apart from one phrase left over from an earlier Spring Boot version; rewriting this README is a later milestone.

## Solution Design
Nowadays any digital business asset must be provided as an API. Read more about the API Economy: `https://www.ibm.com/cloud/api-economy`

Even before this definition exploring a business perspective, there were frameworks that maximize the value delivered by developers at higher speeds. Basically, we want a rich set of tools allowing us to create, run, manage and secure our business functions as APIs. It is desired at least the following features, but not limited to:
- API externalization
  * API exploration
  * Self-service sign up
  * Interactive API testing
  * App key provisioning
  * API usage analytics
  * Rate limit notification
  * Multiple dev communities
- API realization
  * Multi-tenancy
  * Rate limiting
  * Runtime policy enforcement
  * API Deployment
  * OAuth secutiry management
  * Data transformation/redaction
  * Backend service discovery
  * Version Management
  * Analytics support
  * Role-based access control
  * Environment management
  * Monitoring and notification

Usually we call such solutions as API Gateways. It's difficult to separate these solutions from some cloud offerings. In fact, the combination of a comprehensive cloud solution and a good API framework may offer the best tradeoffs, since the cloud will provide additional resources, both to developers and infra people.

### Django Rest Framework

With this in mind and to particularly achieve a rapid value deliver by means of TTD development approach, this prototype was built with Django Rest Framework, which includes a lightweight server to be used locally and have a reduced boiler plate with remarkable performance. In this way the developer can work very fast and has at his disposal a very rich set of tools:
  - Browseable API
  - Auth Support
  - Serializers
  - Throttling

Additionally, Django Rest Framework is cloud agnostic, so, with minimum adaptations the code in this repo can be enhanced to be used in one of the deployment options discussed later in this `README`.

### Deployment Options
It's not the objective of this documentation to dive on the criterias to choose a particular deployment option. Personally, I would recommend a discussion based on the cloud features:
- Compute
- Storage, Backup
- Messaging
- Payment
- Scale
- Analytics
- Fault tolerance, High Availability
- Elasticity
- Security
- Identity Management, Authentication and Authorization
- Monitoring

Here are some well know deployment options:
- Heroku
- Cloudfoundry
- IBM Cloud, It can be deployed on CloudFoundry, Kubernetes and VMs.
- Openshift
- AWS, Here is particular interesting because it can be deployed using ElasticBeanstalk, Lambda and on EC2. Probably also on the new Kubernetes service.
- Boxfuse and AWS
- Google Cloud

## Possible roadmap
A financial institution must have multiple services, several partners to interact with and provide a multitude of features to its customers. At least, but not limited to, the IT department should handle the following business process.

![Financial Services](images/services.png)

The best practices, most certainly, must include an hybrid microservices architecture along with an event driven platform. It is impossible and too costly to handle all this in one system and it can not be synchronous.

THIS IS A HUGE CHALLENGE. More on that TBA.

Following is a conceptual architecture

![Architecture](images/architecture.png)
