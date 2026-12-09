"""
Draft entries and their approval.

A draft is prepared by one person and decided by another. It is not in the
journal: it moves nothing and shows in no balance. Approving it posts a
journal entry in the same transaction, and that entry is the only trace in
the journal. Rejecting or withdrawing it posts nothing.
"""

from django.db import transaction
from django.utils import timezone

from accounts import ledger
from accounts.access import refuse_forbidden_accounts
from accounts.errors import (
    DraftAlreadyDecided,
    DraftNotFound,
    NotThePreparer,
    SelfApproval,
    SelfReversal,
)
from accounts.models import DraftEntry, DraftLine, JournalEntry


def prepare_draft(lines, memo, prepared_by, entry_date=None):
    lines, accounts = ledger.check_draft(lines)
    refuse_forbidden_accounts(prepared_by, accounts.values())
    with transaction.atomic():
        draft = DraftEntry.objects.create(
            memo=memo,
            entry_date=entry_date or timezone.localdate(),
            prepared_by=prepared_by,
        )
        DraftLine.objects.bulk_create(
            DraftLine(
                draft=draft,
                account_id=line.account_id,
                debit_minor=line.debit_minor,
                credit_minor=line.credit_minor,
            )
            for line in lines
        )
    return draft


def locked_pending_draft(draft_id):
    """
    The draft, locked until the transaction ends, if it is still waiting for
    a decision. Two people deciding the same draft at once run one after
    the other, and the second finds it decided.
    """
    try:
        draft = DraftEntry.objects.select_for_update().get(pk=draft_id)
    except DraftEntry.DoesNotExist:
        raise DraftNotFound(draft_id)
    if draft.status != DraftEntry.Status.PENDING:
        raise DraftAlreadyDecided(f'Draft entry {draft_id} is already {draft.status}.')
    return draft


def decide(draft, status, decided_by, note=''):
    draft.status = status
    draft.decided_by = decided_by
    draft.decided_at = timezone.now()
    draft.decision_note = note
    draft.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_note', 'entry'])
    return draft


def approve_draft(draft_id, approved_by, entry_date=None, note=''):
    """
    Post the draft as a journal entry. Everything the ledger checks is
    checked now, against the accounts as they are now: the draft may have
    waited while a balance fell or a period closed. If the entry cannot be
    posted the draft stays pending. `entry_date` moves the entry to another
    date, for a draft whose own date is now in a closed period.
    """
    with transaction.atomic():
        draft = locked_pending_draft(draft_id)
        if draft.prepared_by_id == approved_by.pk:
            raise SelfApproval('A draft is approved by someone other than the person who prepared it.')
        draft.entry = ledger.post_entry(
            [(line.account_id, line.debit_minor, line.credit_minor) for line in draft.lines.order_by('pk')],
            memo=draft.memo,
            entry_date=entry_date or draft.entry_date,
            posted_by=approved_by,
            prepared_by=draft.prepared_by,
        )
        return decide(draft, DraftEntry.Status.APPROVED, approved_by, note)


def reject_draft(draft_id, rejected_by, note=''):
    with transaction.atomic():
        return decide(locked_pending_draft(draft_id), DraftEntry.Status.REJECTED, rejected_by, note)


def withdraw_draft(draft_id, withdrawn_by):
    with transaction.atomic():
        draft = locked_pending_draft(draft_id)
        if draft.prepared_by_id != withdrawn_by.pk:
            raise NotThePreparer('Only the person who prepared a draft can withdraw it.')
        return decide(draft, DraftEntry.Status.WITHDRAWN, withdrawn_by)


def refuse_reversal_of_own_entry(entry_id, user):
    """
    The person who put an entry in the journal is not the person who takes
    it out: neither its poster nor, for an approved draft, its preparer.
    An entry that does not exist is left for the reversal itself to report.
    """
    entry = JournalEntry.objects.filter(pk=entry_id).values('posted_by_id', 'prepared_by_id').first()
    if entry and user.pk in (entry['posted_by_id'], entry['prepared_by_id']):
        raise SelfReversal('An entry is reversed by someone other than the person who posted or prepared it.')
