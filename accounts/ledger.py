"""
The ledger: the only code that inserts journal lines or changes a balance.

An entry is posted in one transaction that locks every account it touches,
checks the entry, updates the cached balances and inserts the entry and its
lines. The database repeats the rules that matter (see migration 0010): an
entry that does not balance cannot commit, and a posted entry cannot be
changed.
"""

from collections import defaultdict, namedtuple

from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounts.access import refuse_forbidden_accounts
from accounts.errors import (
    AccountClosed,
    AccountNotFound,
    BalanceLimitExceeded,
    EntryAlreadyReversed,
    EntryNotFound,
    InsufficientFunds,
    InvalidEntry,
    PeriodClosed,
    UnbalancedEntry,
)
from accounts.models import Account, JournalEntry, JournalLine

Line = namedtuple('Line', 'account_id debit_minor credit_minor')

# The largest value a PostgreSQL bigint holds: about 92 quadrillion in major
# units of a two-decimal currency. Refused here, by name, before the database
# refuses it with an error that would reach the client as a 500.
MAX_MINOR = 2**63 - 1


def debit(account_id, amount_minor):
    return Line(account_id, amount_minor, 0)


def credit(account_id, amount_minor):
    return Line(account_id, 0, amount_minor)


def is_amount(value):
    # bool is a subclass of int; True is not an amount.
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_MINOR


def checked(lines):
    lines = [Line(*line) for line in lines]
    if len(lines) < 2:
        raise InvalidEntry('An entry needs at least two lines.')
    for line in lines:
        if not (is_amount(line.debit_minor) and is_amount(line.credit_minor)):
            raise InvalidEntry(f'debit_minor and credit_minor must be integers between 0 and {MAX_MINOR}.')
        if (line.debit_minor > 0) == (line.credit_minor > 0):
            raise InvalidEntry('Each line is a debit or a credit: exactly one side above zero.')
    return lines


def lock_accounts(account_ids):
    """
    Lock the accounts until the surrounding transaction ends and return them
    by id. They are locked in primary-key order, so that two postings that
    share accounts wait for the same first row instead of each holding one
    and waiting for the other.
    """
    account_ids = sorted(set(account_ids))
    for account_id in account_ids:
        # An id no bigint column can hold is an account that does not exist.
        if not (isinstance(account_id, int) and 0 < account_id <= MAX_MINOR):
            raise AccountNotFound(account_id)
    locked = Account.objects.select_for_update().filter(pk__in=account_ids).order_by('pk')
    accounts = {account.pk: account for account in locked}
    for account_id in account_ids:
        if account_id not in accounts:
            raise AccountNotFound(account_id)
    return accounts


# The name of the advisory lock that guards accounting periods. The trigger
# that refuses an entry dated in a closed period takes it in shared mode, so
# every posting holds it until it commits; closing or reopening a period
# takes it exclusively (accounts/periods.py and a trigger of its own). A
# close therefore waits for the postings in flight, and no posting reads a
# period while it is changing. See migration 0016.
PERIODS_LOCK = 'accounting-periods'


def post_entry(lines, memo, entry_date=None, reverses=None, posted_by=None, prepared_by=None, enforce_access=True):
    """
    Post one balanced entry and return it. Either the entry, all its lines
    and every balance change are committed, or nothing is.
    """
    lines = checked(lines)
    with transaction.atomic():
        accounts = lock_accounts(line.account_id for line in lines)
        return post_to_locked_accounts(
            accounts, lines, memo, entry_date, reverses, posted_by, prepared_by, enforce_access
        )


def post_to_locked_accounts(
    accounts,
    lines,
    memo,
    entry_date=None,
    reverses=None,
    posted_by=None,
    prepared_by=None,
    enforce_access=True,
):
    """
    The body of post_entry, for a caller that has already locked `accounts`
    (with lock_accounts, in this transaction) to check a rule of its own.
    """
    lines = checked(lines)
    # An entry balances within each entity it touches, in each currency.
    debits: defaultdict[tuple[int, str], int] = defaultdict(int)
    credits: defaultdict[tuple[int, str], int] = defaultdict(int)
    changes: defaultdict[int, int] = defaultdict(int)
    entry_date = entry_date or timezone.localdate()
    if enforce_access:
        refuse_forbidden_accounts(posted_by, [accounts[line.account_id] for line in lines])
    for line in lines:
        account = accounts[line.account_id]
        if account.closed_at:
            raise AccountClosed(f'Account {account.pk} is closed.')
        debits[account.entity_id, account.currency] += line.debit_minor
        credits[account.entity_id, account.currency] += line.credit_minor
        net_debit = line.debit_minor - line.credit_minor
        changes[account.pk] += net_debit if account.is_debit_normal else -net_debit
    if debits != credits:
        raise UnbalancedEntry('Debits and credits must be equal in each currency, within each entity.')

    # Every balance is checked before anything is written.
    for account_id, change in changes.items():
        account = accounts[account_id]
        account.balance_minor += change
        if account.balance_minor < 0 and not account.may_go_negative:
            raise InsufficientFunds(f'Account {account.pk} does not hold {-change}.')
        if abs(account.balance_minor) > MAX_MINOR:
            raise BalanceLimitExceeded(f'Account {account.pk} cannot hold a balance that large.')

    for account_id, change in changes.items():
        if change:
            accounts[account_id].save(update_fields=['balance_minor', 'updated_at'])
    try:
        entry = JournalEntry.objects.create(
            entry_date=entry_date,
            memo=memo,
            reverses=reverses,
            posted_by=posted_by,
            prepared_by=prepared_by,
        )
    except IntegrityError as error:
        # The database is the one check of the period: asking first from
        # here would cost every posting two more round trips. The failed
        # insert has spoiled the transaction, and the error leaving the
        # caller's atomic block rolls it back, balance updates included.
        if 'journal_entry_period_open' in str(error) or 'accounting period' in str(error):
            raise PeriodClosed(f'{entry_date} is in a closed accounting period.')
        raise
    JournalLine.objects.bulk_create(
        JournalLine(
            entry=entry,
            account_id=line.account_id,
            debit_minor=line.debit_minor,
            credit_minor=line.credit_minor,
            currency=accounts[line.account_id].currency,
        )
        for line in lines
    )
    return entry


def check_draft(lines):
    """
    What can be said about an entry before it is posted: the lines are well
    formed, the accounts exist and are open, and it balances. Whether the
    money is there is only known at the moment of posting.
    """
    lines = checked(lines)
    accounts = Account.objects.in_bulk({line.account_id for line in lines if is_amount(line.account_id)})
    # An entry balances within each entity it touches, in each currency.
    debits: defaultdict[tuple[int, str], int] = defaultdict(int)
    credits: defaultdict[tuple[int, str], int] = defaultdict(int)
    for line in lines:
        account = accounts.get(line.account_id)
        if account is None:
            raise AccountNotFound(line.account_id)
        if account.closed_at:
            raise AccountClosed(f'Account {account.pk} is closed.')
        debits[account.entity_id, account.currency] += line.debit_minor
        credits[account.entity_id, account.currency] += line.credit_minor
    if debits != credits:
        raise UnbalancedEntry('Debits and credits must be equal in each currency, within each entity.')
    return lines, accounts


def reverse_entry(entry_id, memo=None, posted_by=None, entry_date=None, enforce_access=True):
    """
    Post the entry that undoes `entry_id`: the same lines with debits and
    credits swapped, linked to the original. An entry is reversed at most once.
    """
    with transaction.atomic():
        # Locked so that two reversals of one entry run one after the other;
        # the unique constraint on reverses_id would refuse the second anyway.
        try:
            entry = JournalEntry.objects.select_for_update().get(pk=entry_id)
        except JournalEntry.DoesNotExist:
            raise EntryNotFound(entry_id)
        if JournalEntry.objects.filter(reverses=entry).exists():
            raise EntryAlreadyReversed(f'Journal entry {entry_id} has already been reversed.')
        lines = [Line(line.account_id, line.credit_minor, line.debit_minor) for line in entry.lines.order_by('pk')]
        return post_entry(
            lines,
            memo or f'Reversal of entry {entry.pk}: {entry.memo}',
            reverses=entry,
            posted_by=posted_by,
            entry_date=entry_date,
            enforce_access=enforce_access,
        )


def with_line_totals(accounts, as_of=None):
    on_or_before = Q(lines__entry__entry_date__lte=as_of) if as_of else None
    return accounts.annotate(
        debit_minor=Coalesce(Sum('lines__debit_minor', filter=on_or_before), 0),
        credit_minor=Coalesce(Sum('lines__credit_minor', filter=on_or_before), 0),
    )


def trial_balance(as_of=None, entity_id=None):
    """
    Total debits and credits per account, from the lines, in one query.
    `as_of` keeps entries dated on or before that day; `entity_id` keeps one
    entity's accounts. Totals are per entity and currency, which is the
    level at which the books balance.
    """
    chosen = Account.objects.order_by('entity_id', 'code', 'pk')
    if entity_id is not None:
        chosen = chosen.filter(entity_id=entity_id)
    accounts = list(with_line_totals(chosen, as_of))
    totals: defaultdict[tuple[int, str], dict[str, int]] = defaultdict(lambda: {'debit_minor': 0, 'credit_minor': 0})
    for account in accounts:
        totals[account.entity_id, account.currency]['debit_minor'] += account.debit_minor
        totals[account.entity_id, account.currency]['credit_minor'] += account.credit_minor
    return {
        'as_of': as_of,
        'accounts': accounts,
        'totals': [
            {'entity': entity, 'currency': currency, **total} for (entity, currency), total in sorted(totals.items())
        ],
        'balanced': all(total['debit_minor'] == total['credit_minor'] for total in totals.values()),
    }


def balance_from_lines(account):
    """The balance of an account annotated by with_line_totals, on its normal side."""
    net_debit = account.debit_minor - account.credit_minor
    return net_debit if account.is_debit_normal else -net_debit


def accounts_out_of_balance():
    """Accounts whose cached balance is not the sum of their lines. Empty when the ledger is sound."""
    return [
        account
        for account in with_line_totals(Account.objects.order_by('pk'))
        if account.balance_minor != balance_from_lines(account)
    ]
