# 5. Approvals and separation of duties

- Status: accepted (2026-12-09). Implemented on `modernize/m8-approvals`.
- Date: 2026-12-09

## Context

Until this milestone an entry was in the journal the moment someone with the right permission sent it. Posting and reversing were separate permissions, and nothing stopped one person from holding both and undoing their own work. A user who could post could post to every account.

Accounting controls rest on one idea: the person who creates a transaction is not the person who authorises it. This record is about where that idea is enforced.

## Decision 1: a draft is not in the journal

A draft lives in its own tables, `draft_entry` and `draft_line`. It has no effect on any balance or report.

The alternative is a `status` column on `journal_entry` with the values draft and posted. It was rejected because it breaks the property the journal was built around: every row in `journal_entry` is a posted, balanced, immutable fact. With a status column every query, every trigger and every report would need `WHERE status = 'posted'`, and the append-only trigger would need an exception for drafts. Two tables keep the journal's rule unconditional.

The cost is that a draft's lines are copied into the journal when it is approved, and that draft and entry can be compared only through the link between them.

## Decision 2: the approval is the posting event

`approve_draft` locks the draft, posts the journal entry and marks the draft approved, in one transaction. There is no state between "approved" and "posted", and no background step that could fail in between.

Everything the ledger checks is checked at that moment, against the accounts as they then are. A draft may wait for days. In that time a balance can fall, an account can be closed and a period can be closed. Checking at drafting would be checking the wrong state. A draft is still checked when it is prepared for what cannot change: its lines are well formed, its accounts exist and it balances.

If the entry cannot be posted the draft stays pending, and the approver sees the reason. For a draft dated in a period that closed while it waited, the approver can supply another date; the draft keeps the date it was written with.

Two approvers who act at the same moment run one after the other, because each locks the draft row first. The second finds it decided. A test runs eight at once: one entry.

The entry records both people: `posted_by` is the approver and `prepared_by` is the preparer.

## Decision 3: nobody approves or reverses their own work

- A draft cannot be approved by the user who prepared it. The service refuses it, and a `CHECK` constraint on `draft_entry` holds it for any writer.
- An entry cannot be reversed by the user who posted it or by the user who prepared it. This is checked where a user asks for a reversal, not inside the ledger, because the system reverses entries too: reopening a period reverses its closing entry, possibly at the request of the user who closed it.

These rules hold whatever permissions a user has. Giving one person every permission no longer lets them act alone on the same entry.

## Decision 4: direct posting stays, as a permission

`accounts.post_entries` still posts without an approval. An organisation that wants every entry approved grants `prepare_entries` and `approve_entries` and withholds `post_entries`. It is a permission, not a global setting, because some postings are legitimately direct: an integration, a migration, a transfer between an organisation's own bank accounts.

This means the control is as strong as the way permissions are granted. Nothing here audits that.

## Decision 5: access to an account is checked in the ledger

An account can be marked restricted, with a list of users who may post to it. The check is in `post_to_locked_accounts`, so it covers an entry, a transfer, an approval and a reversal alike; a caller cannot forget it. The approver needs access as well as the preparer.

A posting made for no user (a migration, a period close) is not checked: the close sweeps every income account, whoever may post to each.

The restriction covers posting only. Any authenticated user can still read a restricted account and its lines.

## Consequences

- One approver, one step. There are no approval chains, no amount thresholds, and no rule about who may approve what beyond account access.
- A draft cannot be edited. To change one, withdraw it and prepare another.
- Rejecting and withdrawing keep the draft, with who decided and a note.
- The queue of pending drafts has a partial index, so it stays small however many drafts have been decided.
