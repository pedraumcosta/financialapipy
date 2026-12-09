"""
Bank feeds: importing a bank's lines for an account, and reconciling them
with the journal.

Reconciliation is a workflow, not a guess that becomes fact. The matcher
suggests matches; a person confirms or rejects each one, can match by hand
anything whose amounts agree, and can post an entry straight from a bank
line that has none. Every change to an account's matches happens under one
advisory lock per bank account, so the matcher and a person never work on
the same line at once; partial unique indexes hold the result regardless.
"""

import datetime
import hashlib
from collections import Counter
from itertools import combinations

from django.db import connection, transaction
from django.db.models import Exists, F, Min, OuterRef, Subquery, Sum
from django.utils import timezone

from accounts import ledger
from accounts.errors import (
    AccountNotFound,
    BankLineNotFound,
    MatchAlreadyDecided,
    MatchConflict,
    MatchDoesNotBalance,
    MatchNotFound,
    NotABankAccount,
)
from accounts.locks import advisory_lock
from accounts.models import (
    Account,
    AccountType,
    BankMatch,
    BankMatchItem,
    BankTransaction,
    BankTransactionRevision,
    JournalLine,
)

MATCH_WINDOW = datetime.timedelta(days=3)
# A bank line is tried against sums of up to this many entries, drawn from
# at most this many candidates: 12 candidates give 286 pairs and triples.
MAX_ENTRIES_IN_A_SUM = 3
MAX_SUM_CANDIDATES = 12

# One statement, whatever the size of the file. A line the table already has
# for this account is skipped by the unique constraint. RETURNING lists
# exactly the rows that were inserted, which bulk_create(ignore_conflicts=True)
# cannot report.
INSERT_NEW_LINES = """
    INSERT INTO bank_transaction
        (bank_account_id, external_id, posted_on, amount_minor, description, generated_id, created_at)
    SELECT %s, line.external_id, line.posted_on, line.amount_minor, line.description, line.generated_id, now()
    FROM unnest(%s::text[], %s::date[], %s::bigint[], %s::text[], %s::boolean[])
        AS line (external_id, posted_on, amount_minor, description, generated_id)
    ON CONFLICT (bank_account_id, external_id) DO NOTHING
    RETURNING external_id
"""

# Stored lines whose id is in the feed with different content: the bank
# corrected them. Locked, so that two imports of the same correction do not
# both record it.
SELECT_CORRECTED_LINES = """
    SELECT stored.id, line.posted_on, line.amount_minor, line.description
    FROM unnest(%s::text[], %s::date[], %s::bigint[], %s::text[])
        AS line (external_id, posted_on, amount_minor, description)
    JOIN bank_transaction stored
        ON stored.bank_account_id = %s AND stored.external_id = line.external_id
    WHERE (stored.posted_on, stored.amount_minor, stored.description)
        IS DISTINCT FROM (line.posted_on, line.amount_minor, line.description)
    ORDER BY stored.id
    FOR UPDATE OF stored
"""


def match_lock(bank_account_id):
    advisory_lock(f'bank-match:{bank_account_id}')


def signature(bank_transaction_ids, entry_ids):
    """Identifies a set of bank lines and entries, whatever order they are given in."""
    text = 'b:' + ','.join(map(str, sorted(bank_transaction_ids))) + '|e:' + ','.join(map(str, sorted(entry_ids)))
    return hashlib.sha256(text.encode()).hexdigest()


def bank_account(account_id):
    try:
        account = Account.objects.get(pk=account_id)
    except Account.DoesNotExist:
        raise AccountNotFound(account_id)
    if account.type != AccountType.ASSET:
        raise NotABankAccount(f'Account {account.pk} is a {account.type} account.')
    return account


# Import


def with_ids(lines):
    """
    Give an id to each line the feed sent without one, and keep the last of
    any lines that share an id.

    A generated id is a hash of the date, the amount, the description and
    the position of the line among identical lines of the file: the first
    coffee of the day and the second get different ids, and the same file
    sent again produces the same ids. This holds as long as the bank resends
    whole days. A feed that resends half a day would shift the positions.
    """
    seen: Counter[tuple] = Counter()
    by_id = {}
    for line in lines:
        description = line.get('description', '')
        external_id = line.get('external_id') or ''
        generated = not external_id
        if generated:
            content = (line['posted_on'].isoformat(), line['amount_minor'], description)
            seen[content] += 1
            text = '|'.join(map(str, (*content, seen[content])))
            external_id = 'gen:' + hashlib.sha256(text.encode()).hexdigest()[:40]
        by_id[external_id] = {
            'external_id': external_id,
            'posted_on': line['posted_on'],
            'amount_minor': line['amount_minor'],
            'description': description,
            'generated_id': generated,
        }
    return list(by_id.values())


def column(lines, name):
    return [line[name] for line in lines]


def import_bank_transactions(bank_account_id, lines):
    """
    Store a bank feed. Returns the external ids that were new and those that
    were corrected.

    - A line that is already stored, unchanged, is skipped: sending a feed
      again stores nothing.
    - A line whose id is stored with different content is a correction by
      the bank. The stored line takes the new content, the old content is
      kept as a revision, and if the amount changed, any match the line was
      in is rejected: it no longer adds up. The journal is not touched; the
      line goes back to the unmatched list, marked as corrected.

    When anything changed, matching is queued to run after the commit.
    """
    from accounts.tasks import match_bank_transactions

    with transaction.atomic():
        account = bank_account(bank_account_id)
        lines = with_ids(lines)
        content = [column(lines, name) for name in ('external_id', 'posted_on', 'amount_minor', 'description')]

        with connection.cursor() as cursor:
            cursor.execute(INSERT_NEW_LINES, [account.pk, *content, column(lines, 'generated_id')])
            imported = [row[0] for row in cursor.fetchall()]
            cursor.execute(SELECT_CORRECTED_LINES, [*content, account.pk])
            corrections = cursor.fetchall()

        corrected = []
        if corrections:
            match_lock(account.pk)
        for line_id, posted_on, amount_minor, description in corrections:
            stored = BankTransaction.objects.get(pk=line_id)
            BankTransactionRevision.objects.create(
                bank_transaction=stored,
                posted_on=stored.posted_on,
                amount_minor=stored.amount_minor,
                description=stored.description,
            )
            if stored.amount_minor != amount_minor:
                item = stored.match_items.filter(active=True).select_related('match').first()
                if item:
                    reject(
                        item.match, None, f'The bank corrected line {stored.external_id}: the amounts no longer agree.'
                    )
            stored.posted_on, stored.amount_minor, stored.description = posted_on, amount_minor, description
            stored.corrected_at = timezone.now()
            stored.save(update_fields=['posted_on', 'amount_minor', 'description', 'corrected_at'])
            corrected.append(stored.external_id)

        if imported or corrected:
            # Not .delay() here: a worker could pick the task up before this
            # transaction commits and find no rows, or the transaction could
            # roll back and leave a task for lines that do not exist.
            transaction.on_commit(lambda: match_bank_transactions.delay(account.pk))
        return {'imported': imported, 'corrected': corrected}


# Matches


def active_items(bank_account_id):
    return BankMatchItem.objects.filter(bank_account_id=bank_account_id, active=True)


def unmatched_lines(bank_account_id):
    in_a_match = active_items(bank_account_id).filter(bank_transaction=OuterRef('pk'))
    return BankTransaction.objects.filter(bank_account_id=bank_account_id).exclude(Exists(in_a_match))


def with_match(lines):
    """Annotate bank lines with the id and status of the active match each is in, if any."""
    item = BankMatchItem.objects.filter(bank_transaction=OuterRef('pk'), active=True)
    return lines.annotate(
        match_id=Subquery(item.values('match_id')[:1]),
        match_status=Subquery(item.values('match__status')[:1]),
    )


def entry_effects(bank_account_id, entry_ids=None):
    """
    What each entry did to the bank account: debits less credits of its lines
    on that account, so money in is positive, as in the bank's own figures.
    """
    lines = JournalLine.objects.filter(account_id=bank_account_id)
    if entry_ids is not None:
        lines = lines.filter(entry_id__in=entry_ids)
    return lines.values('entry_id').annotate(
        effect=Sum(F('debit_minor') - F('credit_minor')),
        entry_date=Min('entry__entry_date'),
    )


def create_match(account_id, line_ids, entry_ids, rule, status, user=None):
    """
    Record that these bank lines and these entries are the same money. The
    caller holds match_lock(account_id).
    """
    line_ids, entry_ids = sorted(set(line_ids)), sorted(set(entry_ids))
    lines = list(BankTransaction.objects.filter(pk__in=line_ids, bank_account_id=account_id))
    if len(lines) != len(line_ids):
        missing = sorted(set(line_ids) - {line.pk for line in lines})
        raise BankLineNotFound(missing[0])
    effects = {row['entry_id']: row['effect'] for row in entry_effects(account_id, entry_ids)}
    if not line_ids or len(effects) != len(entry_ids):
        raise MatchDoesNotBalance('A match needs at least one bank line and entries that touch the bank account.')
    if sum(line.amount_minor for line in lines) != sum(effects.values()):
        raise MatchDoesNotBalance(
            f'The bank lines total {sum(line.amount_minor for line in lines)} '
            f'and the entries total {sum(effects.values())}.'
        )
    taken = active_items(account_id).filter(bank_transaction_id__in=line_ids) | active_items(account_id).filter(
        entry_id__in=entry_ids
    )
    if taken.exists():
        raise MatchConflict('A bank line or an entry is already in another match.')

    decided = status == BankMatch.Status.CONFIRMED
    match = BankMatch.objects.create(
        bank_account_id=account_id,
        status=status,
        rule=rule,
        signature=signature(line_ids, entry_ids),
        created_by=user,
        decided_by=user if decided else None,
        decided_at=timezone.now() if decided else None,
    )
    BankMatchItem.objects.bulk_create(
        [BankMatchItem(match=match, bank_account_id=account_id, bank_transaction_id=line_id) for line_id in line_ids]
        + [BankMatchItem(match=match, bank_account_id=account_id, entry_id=entry_id) for entry_id in entry_ids]
    )
    return match


def was_rejected(account_id, line_ids, entry_ids):
    return BankMatch.objects.filter(
        bank_account_id=account_id,
        status=BankMatch.Status.REJECTED,
        signature=signature(line_ids, entry_ids),
    ).exists()


def candidates_for(bank_line):
    """
    Entries that could explain the bank line: they moved money on its account
    in the same direction, within three days of the bank's date, and are in
    no active match on this account.
    """
    account_id = bank_line.bank_account_id
    in_a_match = active_items(account_id).filter(entry=OuterRef('entry_id'))
    rows = (
        entry_effects(account_id)
        .filter(
            entry__entry_date__range=(bank_line.posted_on - MATCH_WINDOW, bank_line.posted_on + MATCH_WINDOW),
        )
        .exclude(Exists(in_a_match))
        .order_by('entry_date', 'entry_id')
    )
    same_direction = [row for row in rows if row['effect'] * bank_line.amount_minor > 0]
    return [(row['entry_id'], row['effect']) for row in same_direction]


def suggest_for(bank_line):
    """The best match not already rejected: one entry for the amount, else two or three that add up to it."""
    account_id = bank_line.bank_account_id
    candidates = candidates_for(bank_line)
    for entry_id, effect in candidates:
        if effect == bank_line.amount_minor and not was_rejected(account_id, [bank_line.pk], [entry_id]):
            return [entry_id], BankMatch.Rule.EXACT
    smaller = [c for c in candidates if abs(c[1]) < abs(bank_line.amount_minor)][:MAX_SUM_CANDIDATES]
    for size in range(2, MAX_ENTRIES_IN_A_SUM + 1):
        for combination in combinations(smaller, size):
            entry_ids = [entry_id for entry_id, _ in combination]
            if sum(effect for _, effect in combination) == bank_line.amount_minor and not was_rejected(
                account_id, [bank_line.pk], entry_ids
            ):
                return entry_ids, BankMatch.Rule.SUM
    return None, None


def suggest_matches(bank_account_id):
    """
    Suggest a match for each bank line of the account that has none. Returns
    the number suggested. Nothing is confirmed here, and running it again
    suggests nothing twice.
    """
    suggested = 0
    with transaction.atomic():
        match_lock(bank_account_id)
        for bank_line in unmatched_lines(bank_account_id).order_by('posted_on', 'pk'):
            entry_ids, rule = suggest_for(bank_line)
            if entry_ids:
                create_match(bank_account_id, [bank_line.pk], entry_ids, rule, BankMatch.Status.SUGGESTED)
                suggested += 1
    return suggested


def manual_match(account_id, line_ids, entry_ids, user):
    """A match chosen by a person: any number of lines and entries whose amounts agree. Confirmed at once."""
    with transaction.atomic():
        bank_account(account_id)
        match_lock(account_id)
        return create_match(account_id, line_ids, entry_ids, BankMatch.Rule.MANUAL, BankMatch.Status.CONFIRMED, user)


def locked_match(match_id):
    """The match, with its account's matches locked. Must be called inside a transaction."""
    account_id = BankMatch.objects.filter(pk=match_id).values_list('bank_account_id', flat=True).first()
    if account_id is None:
        raise MatchNotFound(match_id)
    match_lock(account_id)
    return BankMatch.objects.get(pk=match_id)


def confirm_match(match_id, user):
    with transaction.atomic():
        match = locked_match(match_id)
        if match.status != BankMatch.Status.SUGGESTED:
            raise MatchAlreadyDecided(f'Match {match_id} is already {match.status}.')
        match.status = BankMatch.Status.CONFIRMED
        match.decided_by = user
        match.decided_at = timezone.now()
        match.save(update_fields=['status', 'decided_by', 'decided_at'])
        return match


def reject(match, user, note=''):
    match.status = BankMatch.Status.REJECTED
    match.decided_by = user
    match.decided_at = timezone.now()
    match.note = note
    match.save(update_fields=['status', 'decided_by', 'decided_at', 'note'])
    # Its lines and entries are free again. The match stays, so that the
    # matcher does not suggest the same set a second time.
    match.items.update(active=False)
    return match


def reject_match(match_id, user, note=''):
    """Reject a suggestion, or undo a confirmed match."""
    with transaction.atomic():
        match = locked_match(match_id)
        if match.status == BankMatch.Status.REJECTED:
            raise MatchAlreadyDecided(f'Match {match_id} is already rejected.')
        return reject(match, user, note)


def post_from_bank_line(account_id, line_id, contra_account_id, user, memo=None, entry_date=None):
    """
    Post the entry a bank line calls for, and match the two. Money in is a
    debit to the bank account and a credit to `contra_account_id`; money out
    is the reverse. The entry is dated as the bank dated the line, unless
    told otherwise (that date may be in a closed period).
    """
    with transaction.atomic():
        bank_account(account_id)
        match_lock(account_id)
        try:
            line = BankTransaction.objects.get(pk=line_id, bank_account_id=account_id)
        except BankTransaction.DoesNotExist:
            raise BankLineNotFound(line_id)
        if line.match_items.filter(active=True).exists():
            raise MatchConflict(f'Bank line {line_id} is already in a match.')
        amount = abs(line.amount_minor)
        if line.amount_minor > 0:
            lines = [ledger.debit(account_id, amount), ledger.credit(contra_account_id, amount)]
        else:
            lines = [ledger.debit(contra_account_id, amount), ledger.credit(account_id, amount)]
        entry = ledger.post_entry(
            lines,
            memo=memo or line.description or f'Bank line {line.external_id}',
            entry_date=entry_date or line.posted_on,
            posted_by=user,
        )
        match = create_match(account_id, [line.pk], [entry.pk], BankMatch.Rule.POSTED, BankMatch.Status.CONFIRMED, user)
        return entry, match
