# Releasing

How a version of this service gets from a commit to running, and how to go back. The pipeline is `.github/workflows/release.yml`; the manifests are in `deploy/base/`.

What has and has not been exercised: CI validates the manifests against the Kubernetes schemas and runs the image under load on every push. The deploy job has never run against a cluster, because this repository has none. Read it as a written procedure that a first real release would test.

## What a release does

Pushing a tag such as `v1.4.0` starts it.

1. **Checks.** The same jobs as on every push: lint, format, types, migrations, the migration check, the deployment checklist, the OpenAPI validation, the tests, the image build, the manifests, the load test, the dependency audit.
2. **Image.** Built from `requirements.lock` by hash, pushed to the registry under the tag. The step outputs the image's digest.
3. **Approval.** The deploy job belongs to the `production` environment and waits for whoever may approve it. It is skipped unless the repository variable `DEPLOY_ENABLED` is `true`.
4. **Migrate.** A Job runs `migrate` as the owner of the tables and then `setup_app_role`. The old pods are still serving while it runs.
5. **Roll out.** The manifests are applied with the image named by digest. Web pods are replaced one at a time, a new one ready before an old one stops. Worker and beat follow.
6. **Go back if it failed.** If a rollout does not become ready in five minutes, each Deployment is rolled back to its previous version.

## The rule that makes going back possible

Step 4 changes the schema while the previous release is still running, and step 6 puts the previous release back on the new schema. Both are safe only if **every migration leaves a schema that the previous release can run on**.

In practice a change that removes or renames something takes two releases:

| Release | Schema | Code |
|---|---|---|
| N | **Expand**: add the new column, table or constraint. Nothing is removed. | Writes both old and new; reads the old. |
| N, after it is out | **Backfill** the new from the old, in batches. | |
| N + 1 | **Contract**: drop the old. | Reads and writes the new only. |

Migrations `0004` to `0006` (the float balance to integer minor units) and `0018` to `0020` (the matched-entry column to match rows) are written in those three steps. In this repository's history each trio shipped together, which is fine for a database with no traffic and would not be for one with it: between expand and contract there has to be a release.

Additions are safe in one release: a new nullable column, a new table, a new index built concurrently, a constraint added `NOT VALID` and then validated. `manage.py check_migrations` fails CI on the blocking forms.

A migration cannot be un-run by the pipeline. If one is wrong, the fix is a new migration.

## Going back by hand

```
kubectl -n financialapipy rollout history deployment/web
kubectl -n financialapipy rollout undo deployment/web
kubectl -n financialapipy rollout undo deployment/worker
kubectl -n financialapipy rollout undo deployment/beat
kubectl -n financialapipy rollout status deployment/web
```

Then check, in this order: `GET /healthz` through the ingress; `python manage.py verify_ledger` in a web pod (as the owner role); the failed-task list in the admin.

## What a first installation needs that the pipeline does not create

- PostgreSQL 16 and a role that will own the tables. The migrate Job creates the application's role.
- Redis, for the task queue and for the rate limiter's counters.
- The Secret described in `deploy/base/secret.example.yaml`.
- A TLS certificate in the Secret the Ingress names, and an ingress controller that sets `X-Forwarded-Proto` and `X-Forwarded-For`.
- The values in `deploy/base/config.yaml`: host names, database and Redis addresses.

## Not here

- No infrastructure code for the database, Redis, the cluster or the network.
- No staging environment, canary or automatic promotion.
- No backup, restore or disaster-recovery procedure. For a ledger that is the largest gap in this document.
