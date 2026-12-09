# Financial API Documentation

This API is a prototype to provide financial services for the back-office of an institution. The design, development and roadmap is intended to demonstrate a software development rationale based on best practices.

Questions to this works should be sent to `pcosta@gmail.com`.

## State of this repo

This repository is a prototype written in 2021 on Django 1.11 and MySQL. That version is kept at the tag `v2021-prototype`. It is being rebuilt in December 2026, one milestone at a time. [docs/MODERNIZATION.md](docs/MODERNIZATION.md) lists what was wrong with the 2021 code, what replaced it, what was measured and what is still missing.

Milestones 1 to 3 are done. The code runs on Python 3.12, Django 5.2 LTS and PostgreSQL 16, money is stored as integer minor units, and a transfer is atomic, safe under concurrency and recorded. Since milestone 2 every balance is the sum of the lines of a double-entry journal that the database keeps balanced and append-only. Since milestone 3 a repeated request with an `Idempotency-Key` has one effect, and a bank feed can be imported twice without storing a line twice. There is still no authentication, so this is not ready to deploy.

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
2. Inspect Django
```
Open your browser to: http://localhost:8000/api/v1/accounts/
```
3. Stop PostgreSQL when you are done. Add `-v` to delete its data as well.
```
docker compose down
```

### API
Every amount is an integer in the minor unit of its currency (cents for USD), in a field named `*_minor`, next to a three-letter currency code. `"balance_minor": 65025, "currency": "USD"` is 650.25 dollars. The reasons are in [docs/adr/0001-money-as-integer-minor-units.md](docs/adr/0001-money-as-integer-minor-units.md).

| Method | Path | Body | Success | Refused with |
|---|---|---|---|---|
| GET | `/api/v1/accounts/` | | 200, list of accounts | |
| POST | `/api/v1/accounts/` | `name`; optional `balance_minor` (opening balance, default 0), `currency` (default `USD`), `type` (default `asset`) and `code` (unique) | 201, the account | 400 |
| GET | `/api/v1/accounts/<id>` | | 200, the account | 404 |
| PUT | `/api/v1/accounts/<id>` | `name` | 200, the account | 400, 404 |
| DELETE | `/api/v1/accounts/<id>` | | 204 | 404, 409 |
| POST | `/api/v1/transfers` | `from_account`, `to_account`, `amount_minor` | 201, the transfer | 400, 404, 409, 422 |
| POST | `/api/v1/accounts/<id>/bank-transactions` | `transactions`: a list of `external_id`, `posted_on`, `amount_minor` (signed), optional `description` | 200, counts of new and duplicate lines | 400, 404, 422 |
| GET | `/api/v1/trial-balance` | optional query `as_of=YYYY-MM-DD` | 200, debits and credits per account | 400 |

An account looks like this:
```
{"id": 1, "code": null, "name": "Casper", "type": "asset", "balance_minor": 100000, "currency": "USD", "created_at": "2026-12-05T00:13:02.525337Z", "updated_at": "2026-12-05T00:13:02.525347Z"}
```

The balance of an account is the sum of its lines in the journal, and it changes only when an entry is posted. An opening balance is itself an entry, against the equity account `OPENING-<currency>`, which the API creates when it is first needed. `type` is one of `asset`, `liability`, `equity`, `revenue` and `expense`. `PUT` changes the name and ignores every other field. `DELETE` is refused with 409 while the account holds money (`account_not_empty`) or appears in the journal (`account_has_history`).

A transfer moves `amount_minor` from one asset account to another, as one journal entry: a debit to the destination and a credit to the source. `entry` in the response is the id of that entry:
```
curl -X POST http://localhost:8000/api/v1/transfers \
     -H 'Content-Type: application/json' \
     -d '{"from_account": 1, "to_account": 2, "amount_minor": 2500}'
```
```
{"id": 1, "from_account": 1, "to_account": 2, "amount_minor": 2500, "currency": "USD", "entry": 3, "created_at": "2026-12-05T00:13:02.564016Z"}
```

Both `POST` endpoints that move money accept an `Idempotency-Key` header of up to 255 characters. Send the same key when you repeat a request and it takes effect once:
```
curl -X POST http://localhost:8000/api/v1/transfers \
     -H 'Content-Type: application/json' -H 'Idempotency-Key: 7f9c2e6a' \
     -d '{"from_account": 1, "to_account": 2, "amount_minor": 2500}'
```
The repeat gets the stored response with the header `Idempotent-Replayed: true`. A key is remembered for 48 hours. The design is in [docs/adr/0003-the-idempotency-store.md](docs/adr/0003-the-idempotency-store.md).

A bank feed is imported per bank account. The bank's own id for each line is the duplicate check, so sending a file again is safe:
```
curl -X POST http://localhost:8000/api/v1/accounts/1/bank-transactions \
     -H 'Content-Type: application/json' \
     -d '{"transactions": [{"external_id": "b-881", "posted_on": "2026-12-09", "amount_minor": -2500, "description": "Wire out"}]}'
```
```
{"received": 1, "imported": 1, "duplicates": 0}
```
After the import commits, a background task matches each new line to a journal entry on that account with the same amount, dated within three days.

A request that a rule refuses gets a body with a `code` and a `detail`, for example `{"code": "insufficient_funds", "detail": "Account 1 does not hold 99999999."}`:

| Status | `code` | Meaning |
|---|---|---|
| 400 | | The body could not be read as a request. The response lists the fields at fault. |
| 404 | `account_not_found` | An account in the URL or the body does not exist. |
| 409 | `insufficient_funds` | The source account holds less than `amount_minor`. |
| 409 | `account_not_empty`, `account_has_history` | The account cannot be deleted in its current state. |
| 422 | `invalid_amount` | `amount_minor` is not a positive integer. |
| 422 | `same_account` | `from_account` and `to_account` are the same account. |
| 422 | `currency_mismatch` | The two accounts are in different currencies. |
| 422 | `not_an_asset_account` | A transfer names an account that is not an asset account. |
| 422 | `not_a_bank_account` | A bank feed was sent for an account that is not an asset account. |
| 400 | `invalid_idempotency_key` | The `Idempotency-Key` header is empty or longer than 255 characters. |
| 409 | `idempotency_key_in_use` | A request with this key is still being processed. |
| 422 | `idempotency_key_reused` | This key was already used for a different request. |

The 2021 route `GET /api/v1/transfer/<from>/<to>/<amount>` is gone.

The trial balance lists, for every account, the total of its debit lines and of its credit lines, with a total per currency. `balanced` is true when debits equal credits in every currency, which the database guarantees for anything posted through it:
```
{"as_of": null, "balanced": true,
 "totals": [{"currency": "USD", "debit_minor": 102500, "credit_minor": 102500}],
 "accounts": [{"id": 1, "code": null, "name": "Casper", "type": "asset", "currency": "USD", "debit_minor": 100000, "credit_minor": 2500}, ...]}
```

`python manage.py verify_ledger` checks that every stored balance equals the sum of its lines.

### Current version issues and limitations
- No API authentication: anyone who can reach the API can open an account with any balance and move money.
- No accounting periods: an entry can be posted with any date, and nothing is ever closed.
- A journal entry can be reversed in code, but no endpoint posts a general entry or a reversal yet.
- Without an `Idempotency-Key`, a transfer request that is sent twice is executed twice.
- The API uses the database PK as the account identifier.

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
