# 7. Receivables, payables and the control account

- Status: accepted (2026-12-09). Implemented on `modernize/m10-receivables`.
- Date: 2026-12-09

## Context

The journal can say that customers owe 42,000. It cannot say which customers, for which invoices, or how late they are. That detail is a subledger: documents (invoices sent, bills received) and the payments applied to them. This record is about how the subledger and the journal are kept telling the same story.

## Decision 1: one control account per kind and currency, posted to only by this module

Every invoice debits `AR-<currency>`; every bill credits `AP-<currency>`. Payments move the same accounts the other way. The module creates them on first use and marks them restricted with nobody listed, so the per-account check of milestone 8 refuses any user who tries to post to them by hand. The module itself posts with that check off, recording the user.

The invariant this buys: **the balance of a control account equals the outstanding amount of its open documents.** `receivables.tie_out()` compares the two, `manage.py verify_ledger` runs it, and a test changes a document behind the module's back and watches the check fail.

The alternative is one receivable account per customer in the chart of accounts. Then the journal alone answers "what does Acme owe", and no tie-out is needed. It was rejected because it puts thousands of rows in the chart, makes every report that lists accounts unusable, and still does not say which invoice a payment was for.

## Decision 2: a draft posts nothing; issuing is the posting event; an issued amount never changes

The same shape as a draft journal entry. A draft document can be created with any lines and has no effect. Issuing it dates it, numbers it and posts its entry, in one transaction. From then on its total is fixed. It is paid, or it is voided by reversing its entry.

There is no editing of an issued document and no credit note. A correction is a void and a new document.

## Decision 3: invoice numbers have no gaps

Tax authorities in many countries require invoice numbers to be consecutive. A database sequence does not give that: a transaction that takes a number and rolls back leaves a hole.

Numbers come from a row in `document_sequence`, locked with `SELECT ... FOR UPDATE` and incremented in the transaction that issues the invoice. If issuing fails, the increment rolls back with it. A test issues an invoice dated in a closed period, which takes a number and then fails to post, and checks that the next invoice gets that number. Twelve invoices issued at the same moment get the numbers 1 to 12.

The cost is that issuing is serialized: one invoice at a time, for as long as its transaction lasts. That is a real limit on throughput, accepted because the requirement is legal and the transaction is short. A voided invoice keeps its number.

Bills are not numbered here. They carry the vendor's number in `reference`.

## Decision 4: a payment is applied in full, under the documents' row locks

A payment names the documents it pays and how much goes to each; the amounts must add up to the payment. The documents are locked in id order before their outstanding amounts are read, so two payments for the same invoice run one after the other and the second sees what the first left. Eight simultaneous payments for the whole of one invoice: one is applied, seven are refused.

`invoice.paid_minor` is a cache of the applications, kept under that lock, and a `CHECK` constraint refuses a row that is paid more than its total.

Not allowing money on account (a payment larger than what it is applied to) is a simplification. It avoids customer credits, which would make the receivable control account able to go negative and would need their own application step.

Voiding a payment reverses its entry and reopens what it paid.

## Decision 5: aging is one query over open documents

`aging(kind, as_of)` returns, per party, what is outstanding in five buckets by days past due. The outstanding amount as of a date is the total less the applications of payments made on or before it. The buckets are a `CASE` on the due date. A partial index on open documents by due date serves it.

## Consequences

- A payment's entry is an ordinary entry on a bank account, so reconciliation (milestone 9) suggests it for the bank line that shows the money arriving.
- Documents respect periods like any entry: issuing or voiding with a date in a closed period is refused, and a void can be given another date.
- One currency per document, and a payment must be in the currency of its documents. No tax, no discounts, no partial credit, no recurring invoices, no dunning.
- Issuing and paying need `accounts.post_entries`. A bill is not routed through the approval of milestone 8.
