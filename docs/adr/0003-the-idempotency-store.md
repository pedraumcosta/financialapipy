# 3. The idempotency store

- Status: accepted (2026-12-09). Implemented on `modernize/m3-idempotency`.
- Date: 2026-12-09

## Context

A client that sends `POST /api/v1/transfers`, loses the connection and sends it again cannot know whether the first request moved the money. Without help from the server the choice is between paying twice and not paying. The usual help is an `Idempotency-Key` header: the client names the request, and the server promises that one name has one effect.

The contract chosen is the common one for payment and accounting APIs:

| Request | Response |
|---|---|
| A key seen for the first time | The view runs. Its response is stored with the key. |
| The same key and the same request, within 48 hours | The stored response, with `Idempotent-Replayed: true`. |
| The same key with a different method, path or body | 422 `idempotency_key_reused` |
| The same key while the first request is still running | 409 `idempotency_key_in_use` |

## Decision 1: a table of its own, holding the response

`idempotency_key` has the key (unique), a SHA-256 fingerprint of the method, path and body, and the status and body of the response.

The alternative is a nullable unique `idempotency_key` column on `journal_entry`. It makes a duplicate impossible, and that is all it does: it cannot replay a response, cannot detect a changed body, covers only requests that create an entry, and cannot expire a key without updating a table that is append-only.

The body is fingerprinted as JSON with sorted keys, so the order of the fields does not matter.

## Decision 2: the key, the work and the response are one transaction

The view runs inside the transaction that inserts the key row. The key therefore exists if and only if the work was committed. A request that crashes half-way leaves neither, and the client can send it again with the same key.

The alternative stores the key first, in its own transaction, in a state such as "started", and updates it when the work is done. That allows the work to run outside a database transaction, which is needed when the work is a call to another system. It also creates a state that a crash leaves behind, and with it a recovery process. Nothing here calls another system, so the simpler design was taken. This would be revisited before any endpoint made an outbound call.

## Decision 3: "still running" is an advisory lock, not a row

With one transaction, a second request with the same key would naturally wait on the unique index until the first commits, then replay. The contract asks for a 409 at once, without waiting.

Before anything else the wrapper takes `pg_try_advisory_xact_lock` on a hash of the key. It never waits: if another transaction holds it, the answer is 409. The lock belongs to the transaction, so it is released on commit, on rollback and when the connection dies. There is no "in progress" row to clean up.

After the lock is held, the key is read. PostgreSQL's default isolation level, READ COMMITTED, gives each statement a fresh snapshot, so this read sees whatever the previous holder committed. The unique constraint on the key remains as the backstop.

Two keys can hash to the same lock number. The effect is a 409 for a request that could have run; the client retries.

Measured: 16 simultaneous requests with one key produced one transfer, one 201 and fifteen 409s, in five runs out of five. Without a key the same 16 requests produce 16 transfers.

## Decision 4: what is stored

A response is stored when the view reached a decision: a success, or a refusal by a business rule (404, 409, 422). A refusal is replayed even if the rule would pass now; trying again takes a new key. This is deliberate: a key names one attempt.

A 400 for a body that could not be read is not stored, and neither is a 5xx.

## Consequences

- The header is optional. A request without it behaves as before.
- A key belongs to the user who sent it (since milestone 4: the key is unique per user, and the lock name includes the user). As first written, in milestone 3, the API had no users and keys were global.
- Keys older than 48 hours are ignored and overwritten on use. `manage.py purge_idempotency_keys` deletes them; nothing schedules it yet.
- The bank-feed import does not use the header. It is idempotent by its data: the bank's own id for each line, unique per bank account.
- Every stored response is a row and a JSON body. At volume the table needs the purge to run, and possibly partitioning by day.
