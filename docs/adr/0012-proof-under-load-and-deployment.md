# 12. Proof under load, and deployment

- Status: accepted (2026-12-09). Implemented on `modernize/m14-load-and-deploy`.
- Date: 2026-12-09

## Context

Every measurement in the modernization notes came from one machine and mostly from one client, and the concurrency tests ran in one process. Section 3 named three cases its tests did not cover. Section 9 said there was no load test, no deployment and no release procedure. This record is about what was added and where the line was drawn.

## Decision 1: a load test whose result is a verdict on the books

`loadtest/loadtest.py` drives a running service from several processes with several threads each: transfers between random accounts (so pairs collide and opposite directions are as likely as not), a quarter of them sent three times under one idempotency key, with reads, searches and trial balances mixed in.

It reports throughput and latency, and those are not what it is for. It then reads every account back through the API and fails unless: the accounts hold exactly what they were opened with; none is below zero; the trial balance balances; no key produced more than one transfer; and no request got an answer other than success, a refusal by a rule, or a retryable 503. `verify_ledger` is run afterwards on the server side.

It uses only the standard library, so that it runs anywhere the repository does, including CI, where it runs for twenty seconds on every push against the Compose profile: three gunicorn workers on the restricted database role.

What it is not: a capacity test. Twenty seconds on a shared CI runner says nothing about how many requests a second a deployment can take. It answers whether the service stays correct when several processes work the same rows at once.

## Decision 2: the three uncovered cases, covered

- **More than one application process**: the load test.
- **A delete racing a transfer**, in both orders. A transfer into an account being deleted waits and then finds it gone; a delete of an account a transfer is paying into waits and is then refused, because it sees the money that arrived.
- **Isolation levels above the default.** The service is written for READ COMMITTED, where a statement that waited for a row sees it as it is after the wait. Under REPEATABLE READ or SERIALIZABLE, PostgreSQL refuses instead, with a serialization failure. A test runs two transfers of 600 from 1,000 at each level: one succeeds, the other fails with that error, and no money is created. So a stricter level costs retries and never correctness.

That error, a deadlock and a lock timeout now all reach the client the same way: 503 `busy` with `Retry-After`, nothing written, safe to send again. Before, the first two were a 500.

Not done: the service does not retry on its own. A retry inside the request would be invisible to the client and would hide a contention problem; the client, or a proxy, retries.

## Decision 3: deployment as manifests that are validated and not applied

`deploy/base/` describes the service on Kubernetes: a migration Job, Deployments for web, worker and beat, a Service, an Ingress, a disruption budget, a ConfigMap, and the shape of the Secret. The choices in them are the ones the earlier records made:

- The Job migrates as the owner and then sets up the application's role; everything else runs as that role.
- Web pods are replaced one at a time with none unavailable; readiness is `/healthz`, which asks the database, and a pod that cannot reach it is taken out of service, not restarted.
- Beat is one replica with the Recreate strategy: two would send every scheduled task twice.
- Every container runs as a numbered non-root user with a read-only root filesystem and no capabilities. The image was run that way here to check it starts.

CI renders them with kustomize and validates them against the Kubernetes schemas. No cluster is involved, and that is the limit of what is claimed: they are well formed and consistent with the image; they have not carried traffic.

The database and Redis are not in the manifests. They are assumed to be managed services.

## Decision 4: a release pipeline with a rule for going back

`release.yml`, on a tag: run the checks, build and publish the image, wait for approval, migrate, roll out by digest, undo the rollout if it does not become ready. `docs/RELEASE.md` is the procedure in words.

Rolling back code is easy. What makes it safe is a rule about migrations: each one must leave a schema the previous release can run on, so that the old pods survive the migration and can be put back after it. That is expand, backfill, contract across two releases, and the release document says so with this repository's own migrations as the examples.

The deploy job has not run. It is skipped unless a repository variable turns it on.

## Consequences

- CI is longer: a load job and a manifest job next to the tests.
- Pushing a `v*` tag publishes an image to the registry. Nothing is deployed unless a cluster is configured.
- Backup and restore are not addressed anywhere in this repository. For a system of record that is the largest remaining gap.
