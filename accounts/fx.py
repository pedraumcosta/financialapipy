"""
Working in more than one currency: exchanging money between two accounts,
revaluing what foreign balances are worth, and reporting a group of
entities as one, in one currency.

An entity keeps its books in its base currency. A line on an account in
another currency carries two amounts: the amount in the account's currency
and what it was worth in the base currency on the day. The first is what
the bank holds; the second is what the books balance in.
"""

from collections import defaultdict
from typing import Any

from django.db import transaction
from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounts import ledger, rates
from accounts.errors import EntityNotFound, InvalidExchange, NotAnAssetAccount
from accounts.models import Account, AccountType, Entity, JournalLine

MONETARY = (AccountType.ASSET, AccountType.LIABILITY)


def system_account(entity, code, name, type):
    account, _ = Account.objects.get_or_create(
        entity=entity, code=code, defaults={'name': name, 'type': type, 'currency': entity.base_currency}
    )
    return account


# Exchange


def exchange(from_account_id, to_account_id, from_amount_minor, to_amount_minor, posted_by=None):
    """
    Turn money in one currency into money in another, between two asset
    accounts of one entity: `from_amount_minor` leaves the first and
    `to_amount_minor` arrives in the second, at whatever rate the bank gave.

    Both lines carry the same base amount, so the entry balances in the base
    currency by construction: the base-currency side of the deal if there is
    one, otherwise the amount given up at the book rate of the day. Any
    difference between the bank's rate and the book rate stays in the
    foreign account's base value until the next revaluation.
    """
    for amount in (from_amount_minor, to_amount_minor):
        if not ledger.is_amount(amount) or amount == 0:
            raise InvalidExchange('Both amounts must be positive integers.')
    with transaction.atomic():
        accounts = ledger.lock_accounts([from_account_id, to_account_id])
        if len(accounts) < 2:
            raise InvalidExchange('An exchange is between two different accounts.')
        source, destination = accounts[from_account_id], accounts[to_account_id]
        for account in (source, destination):
            if account.type != AccountType.ASSET:
                raise NotAnAssetAccount(f'Account {account.pk} is a {account.type} account.')
        if source.entity_id != destination.entity_id:
            raise InvalidExchange('The two accounts belong to different entities.')
        if source.currency == destination.currency:
            raise InvalidExchange('Both accounts are in the same currency; this is an ordinary transfer.')
        base_currency = source.entity.base_currency
        today = timezone.localdate()
        if source.currency == base_currency:
            base = from_amount_minor
        elif destination.currency == base_currency:
            base = to_amount_minor
        else:
            base = rates.convert(from_amount_minor, source.currency, base_currency, today)
        return ledger.post_to_locked_accounts(
            accounts,
            [
                ledger.Line(destination.pk, to_amount_minor, 0, base, 0),
                ledger.Line(source.pk, 0, from_amount_minor, 0, base),
            ],
            memo=f'Exchange of {source.currency} for {destination.currency}',
            entry_date=today,
            posted_by=posted_by,
        )


# Revaluation


def revalue(entity_id, as_of=None, posted_by=None):
    """
    Bring the base value of every foreign-currency asset and liability of an
    entity to the rate of `as_of`.

    For each such account: what its balance is worth at that rate, less what
    the books carry it at, is a gain or a loss. One entry adjusts the base
    value of each account, without touching its balance in its own
    currency, against the entity's exchange gain or loss account. Returns
    the entry, or None when nothing had moved. Running it twice at the same
    rate posts nothing the second time.
    """
    as_of = as_of or timezone.localdate()
    with transaction.atomic():
        try:
            entity = Entity.objects.get(pk=entity_id)
        except Entity.DoesNotExist:
            raise EntityNotFound(entity_id)
        gain = system_account(entity, 'FX-GAIN', 'Exchange gains', AccountType.REVENUE)
        loss = system_account(entity, 'FX-LOSS', 'Exchange losses', AccountType.EXPENSE)
        foreign = Account.objects.filter(entity=entity, type__in=MONETARY).exclude(currency=entity.base_currency)
        # Locked before their balances are read, like any posting.
        accounts = ledger.lock_accounts([*foreign.values_list('pk', flat=True), gain.pk, loss.pk])

        lines = []
        gained = lost = 0
        totals = ledger.with_line_totals(Account.objects.filter(pk__in=accounts), as_of=as_of)
        for account in totals.order_by('pk'):
            if account.pk in (gain.pk, loss.pk):
                continue
            held = account.debit_minor - account.credit_minor
            carried = account.debit_base - account.credit_base
            worth = rates.convert(held, account.currency, entity.base_currency, as_of)
            change = worth - carried
            if change > 0:
                lines.append(ledger.Line(account.pk, 0, 0, change, 0))
                gained += change
            elif change < 0:
                lines.append(ledger.Line(account.pk, 0, 0, 0, -change))
                lost += -change
        if not lines:
            return None
        if gained:
            lines.append(ledger.credit(gain.pk, gained))
        if lost:
            lines.append(ledger.debit(loss.pk, lost))
        return ledger.post_to_locked_accounts(
            accounts,
            lines,
            memo=f'Revaluation of foreign balances at {as_of}',
            entry_date=as_of,
            posted_by=posted_by,
            # A system operation: it adjusts every foreign account, whoever may post to each.
            enforce_access=False,
        )


# Consolidation


def group_of(entity):
    """The entity and every entity below it."""
    members, frontier = [entity], [entity]
    while frontier:
        frontier = list(Entity.objects.filter(parent__in=frontier))
        members += frontier
    return members


def consolidate(entity_id, as_of=None, currency=None):
    """
    The entity and its subsidiaries as if they were one, in one currency.
    A report: nothing is posted.

    1. Each account's balance, in its entity's base currency, is translated
       to the reporting currency. Assets and liabilities at the rate of
       `as_of`, since that is what they are worth now. Equity, revenue and
       expenses at the rate of the day of each entry, since that is what
       they were worth when they happened.
    2. Intercompany accounts between two members of the group are left out:
       a debt of the group to itself is not a debt.
    3. Translating at different rates leaves the total a little off zero.
       That difference is the translation adjustment, reported as its own
       line so that the report balances and the amount is visible.
    """
    as_of = as_of or timezone.localdate()
    try:
        parent = Entity.objects.get(pk=entity_id)
    except Entity.DoesNotExist:
        raise EntityNotFound(entity_id)
    currency = currency or parent.base_currency
    members = {member.pk: member for member in group_of(parent)}

    # One query: each account's net base movement per day.
    per_day = (
        JournalLine.objects.filter(account__entity__in=members, entry__entry_date__lte=as_of)
        .values('account_id', 'entry__entry_date')
        .annotate(
            net=Sum(Coalesce('debit_base', 'debit_minor')) - Sum(Coalesce('credit_base', 'credit_minor')),
        )
    )
    accounts = Account.objects.in_bulk({row['account_id'] for row in per_day})
    translated: defaultdict[int, int] = defaultdict(int)
    carried: defaultdict[int, int] = defaultdict(int)
    for row in per_day:
        account = accounts[row['account_id']]
        carried[account.pk] += row['net']
        if account.type not in MONETARY:
            base = members[account.entity_id].base_currency
            translated[account.pk] += rates.convert(row['net'], base, currency, row['entry__entry_date'])
    for account_id, net in carried.items():
        account = accounts[account_id]
        if account.type in MONETARY:
            translated[account_id] = rates.convert(net, members[account.entity_id].base_currency, currency, as_of)

    rows: list[dict[str, Any]] = []
    eliminated: list[dict[str, Any]] = []
    for account_id in sorted(translated, key=lambda pk: (accounts[pk].entity_id, accounts[pk].code or '', pk)):
        account, net = accounts[account_id], translated[account_id]
        item: dict[str, Any] = {
            'entity': account.entity_id,
            'account': account.pk,
            'code': account.code,
            'name': account.name,
            'type': account.type,
            'debit': max(net, 0),
            'credit': max(-net, 0),
        }
        (eliminated if account.counterparty_id in members else rows).append(item)

    net_total = sum(item['debit'] - item['credit'] for item in rows)
    adjustment = -net_total
    by_type: defaultdict[str, int] = defaultdict(int)
    for item in rows:
        by_type[item['type']] += item['debit'] - item['credit']
    return {
        'entity': parent.pk,
        'entities': sorted(members),
        'as_of': as_of,
        'currency': currency,
        'accounts': rows,
        'eliminated': eliminated,
        # What the removed intercompany balances add up to: zero when the
        # two sides of each pair translate to the same amount.
        'elimination_difference': sum(item['debit'] - item['credit'] for item in eliminated),
        'translation_adjustment': {'debit': max(adjustment, 0), 'credit': max(-adjustment, 0)},
        'totals': {
            'debit': sum(item['debit'] for item in rows) + max(adjustment, 0),
            'credit': sum(item['credit'] for item in rows) + max(-adjustment, 0),
        },
        # Net debit per account type, before the translation adjustment.
        'by_type': dict(sorted(by_type.items())),
    }
