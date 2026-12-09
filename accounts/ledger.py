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

from accounts import rates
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
from accounts.observability import ENTRIES_POSTED

# A line of an entry to post. debit_base and credit_base are the amounts in
# the base currency of the account's entity; left as None, the ledger works
# them out (see with_base_amounts).
Line = namedtuple('Line', 'account_id debit_minor credit_minor debit_base credit_base', defaults=(None, None))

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
        if line.debit_base is None and line.credit_base is None:
            if (line.debit_minor > 0) == (line.credit_minor > 0):
                raise InvalidEntry('Each line is a debit or a credit: exactly one side above zero.')
            continue
        # With base amounts given, one side is zero in both currencies. The
        # other may be zero in the account's currency: a revaluation changes
        # what a balance is worth, not the balance.
        if not (is_amount(line.debit_base) and is_amount(line.credit_base)):
            raise InvalidEntry(f'debit_base and credit_base must both be integers between 0 and {MAX_MINOR}.')
        debit_side = line.debit_minor > 0 or line.debit_base > 0
        credit_side = line.credit_minor > 0 or line.credit_base > 0
        if debit_side == credit_side:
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
    # of=('self',): the accounts are locked; the entities joined in to know
    # each one's base currency are not.
    locked = (
        Account.objects.select_for_update(of=('self',))
        .select_related('entity')
        .filter(pk__in=account_ids, balance_derived=False)
        .order_by('pk')
    )
    accounts = {account.pk: account for account in locked}
    if len(accounts) < len(account_ids):
        # The rest either do not exist or keep no balance on their row.
        # Those need no lock: there is nothing on the row to protect. This
        # second query runs only when such an account is involved.
        unlocked = Account.objects.select_related('entity').filter(pk__in=account_ids, balance_derived=True)
        accounts.update({account.pk: account for account in unlocked})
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
    entry_date = entry_date or timezone.localdate()
    if enforce_access:
        refuse_forbidden_accounts(posted_by, [accounts[line.account_id] for line in lines])
    for line in lines:
        if accounts[line.account_id].closed_at:
            raise AccountClosed(f'Account {line.account_id} is closed.')
    lines = with_base_amounts(lines, accounts, entry_date)
    changes: defaultdict[int, int] = defaultdict(int)
    for line in lines:
        account = accounts[line.account_id]
        net_debit = line.debit_minor - line.credit_minor
        changes[account.pk] += net_debit if account.is_debit_normal else -net_debit

    # Every balance is checked before anything is written.
    for account_id, change in changes.items():
        account = accounts[account_id]
        if account.balance_derived:
            continue
        account.balance_minor += change
        if account.balance_minor < -account.overdraft_limit_minor and not account.may_go_negative:
            raise InsufficientFunds(f'Account {account.pk} does not hold {-change}.')
        if abs(account.balance_minor) > MAX_MINOR:
            raise BalanceLimitExceeded(f'Account {account.pk} cannot hold a balance that large.')

    for account_id, change in changes.items():
        if change and not accounts[account_id].balance_derived:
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
    # Counted when the entry is really there: after the commit, not before.
    transaction.on_commit(ENTRIES_POSTED.inc)
    JournalLine.objects.bulk_create(
        JournalLine(
            entry=entry,
            account_id=line.account_id,
            debit_minor=line.debit_minor,
            credit_minor=line.credit_minor,
            currency=accounts[line.account_id].currency,
            **stored_base(line),
        )
        for line in lines
    )
    return entry


def stored_base(line):
    """The base columns of a line: NULL when the base amounts are the amounts themselves."""
    if (line.debit_base, line.credit_base) == (line.debit_minor, line.credit_minor):
        return {'debit_base': None, 'credit_base': None}
    return {'debit_base': line.debit_base, 'credit_base': line.credit_base}


def with_base_amounts(lines, accounts, entry_date):
    """
    Give every line its amount in the base currency of its account's entity,
    and check that each entity's lines balance there.

    - A line on an account kept in the base currency: the amount itself.
    - A line that came with base amounts: those.
    - Any other line: its amount converted at the rate of the entry's date.

    Converting line by line rounds line by line, so an entry that balances
    in a foreign currency can be a minor unit out in the base currency. When
    every line of an entity in a currency was converted here and they
    balance in that currency, the difference goes on the largest of them.
    """
    resolved = []
    converted: defaultdict[tuple[int, str], list[int]] = defaultdict(list)
    given: set[tuple[int, str]] = set()
    for index, line in enumerate(lines):
        account = accounts[line.account_id]
        key = (account.entity_id, account.currency)
        if line.debit_base is not None:
            given.add(key)
        elif account.currency == account.entity.base_currency:
            line = line._replace(debit_base=line.debit_minor, credit_base=line.credit_minor)
        else:
            base = account.entity.base_currency
            line = line._replace(
                debit_base=rates.convert(line.debit_minor, account.currency, base, entry_date),
                credit_base=rates.convert(line.credit_minor, account.currency, base, entry_date),
            )
            converted[key].append(index)
        resolved.append(line)

    for key, indexes in converted.items():
        if key in given:
            continue
        group = [resolved[index] for index in indexes]
        if sum(line.debit_minor for line in group) != sum(line.credit_minor for line in group):
            continue
        excess = sum(line.debit_base for line in group) - sum(line.credit_base for line in group)
        if excess:
            side = 'debit_base' if excess > 0 else 'credit_base'
            index = max(indexes, key=lambda i: getattr(resolved[i], side))
            resolved[index] = resolved[index]._replace(**{side: getattr(resolved[index], side) - abs(excess)})

    debits: defaultdict[int, int] = defaultdict(int)
    credits: defaultdict[int, int] = defaultdict(int)
    for line in resolved:
        entity_id = accounts[line.account_id].entity_id
        debits[entity_id] += line.debit_base
        credits[entity_id] += line.credit_base
    if debits != credits:
        raise UnbalancedEntry("Debits and credits must be equal within each entity, in the entity's base currency.")
    return resolved


def check_draft(lines, entry_date=None):
    """
    What can be said about an entry before it is posted: the lines are well
    formed, the accounts exist and are open, and it balances at the rates
    known now. Whether the money is there is only known at the moment of posting.
    """
    lines = checked(lines)
    wanted = {line.account_id for line in lines if is_amount(line.account_id)}
    accounts = Account.objects.select_related('entity').in_bulk(wanted)
    for line in lines:
        account = accounts.get(line.account_id)
        if account is None:
            raise AccountNotFound(line.account_id)
        if account.closed_at:
            raise AccountClosed(f'Account {account.pk} is closed.')
    with_base_amounts(lines, accounts, entry_date or timezone.localdate())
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
        # The same lines with the sides swapped, at the base amounts of the
        # original: a reversal undoes what was posted, not what it would be
        # worth at today's rate.
        lines = [
            Line(line.account_id, line.credit_minor, line.debit_minor, line.credit_base, line.debit_base)
            for line in entry.lines.order_by('pk')
        ]
        return post_entry(
            lines,
            memo or f'Reversal of entry {entry.pk}: {entry.memo}',
            reverses=entry,
            posted_by=posted_by,
            entry_date=entry_date,
            enforce_access=enforce_access,
        )


def with_line_totals(accounts, as_of=None):
    """Annotate accounts with their total debits and credits, in their own currency and in the base currency."""
    on_or_before = Q(lines__entry__entry_date__lte=as_of) if as_of else None
    return accounts.annotate(
        debit_minor=Coalesce(Sum('lines__debit_minor', filter=on_or_before), 0),
        credit_minor=Coalesce(Sum('lines__credit_minor', filter=on_or_before), 0),
        debit_base=Coalesce(Sum(Coalesce('lines__debit_base', 'lines__debit_minor'), filter=on_or_before), 0),
        credit_base=Coalesce(Sum(Coalesce('lines__credit_base', 'lines__credit_minor'), filter=on_or_before), 0),
    )


def trial_balance(as_of=None, entity_id=None):
    """
    Total debits and credits per account, from the lines, in one query.
    `as_of` keeps entries dated on or before that day; `entity_id` keeps one
    entity's accounts.

    `totals` are in each account's own currency, per entity and currency.
    `base_totals` are in each entity's base currency, which is where its
    books balance: `balanced` is about those.
    """
    chosen = Account.objects.select_related('entity').order_by('entity_id', 'code', 'pk')
    if entity_id is not None:
        chosen = chosen.filter(entity_id=entity_id)
    accounts = list(with_line_totals(chosen, as_of))
    totals: defaultdict[tuple[int, str], dict[str, int]] = defaultdict(lambda: {'debit_minor': 0, 'credit_minor': 0})
    base: defaultdict[tuple[int, str], dict[str, int]] = defaultdict(lambda: {'debit_base': 0, 'credit_base': 0})
    for account in accounts:
        totals[account.entity_id, account.currency]['debit_minor'] += account.debit_minor
        totals[account.entity_id, account.currency]['credit_minor'] += account.credit_minor
        base[account.entity_id, account.entity.base_currency]['debit_base'] += account.debit_base
        base[account.entity_id, account.entity.base_currency]['credit_base'] += account.credit_base
    return {
        'as_of': as_of,
        'accounts': accounts,
        'totals': [
            {'entity': entity, 'currency': currency, **total} for (entity, currency), total in sorted(totals.items())
        ],
        'base_totals': [
            {'entity': entity, 'currency': currency, **total} for (entity, currency), total in sorted(base.items())
        ],
        'balanced': all(total['debit_base'] == total['credit_base'] for total in base.values()),
    }


def balance_from_lines(account):
    """The balance of an account annotated by with_line_totals, on its normal side."""
    net_debit = account.debit_minor - account.credit_minor
    return net_debit if account.is_debit_normal else -net_debit


def balances_of(accounts):
    """
    The balance of each account, by id: the cached column, or for an account
    that keeps none, the sum of its lines. One query for all of the latter.
    """
    balances = {account.pk: account.balance_minor for account in accounts if not account.balance_derived}
    derived = [account.pk for account in accounts if account.balance_derived]
    if derived:
        for account in with_line_totals(Account.objects.filter(pk__in=derived)):
            balances[account.pk] = balance_from_lines(account)
    return balances


def balance_of(account):
    return balances_of([account])[account.pk]


def accounts_out_of_balance():
    """Accounts whose cached balance is not the sum of their lines. Empty when the ledger is sound."""
    return [
        account
        for account in with_line_totals(Account.objects.filter(balance_derived=False).order_by('pk'))
        if account.balance_minor != balance_from_lines(account)
    ]
