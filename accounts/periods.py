"""
Accounting periods: creating them, closing them and reopening them.

Closing a period is the promise that its numbers will not change. After it,
no entry can be posted with a date inside the period; a correction is posted
in an open period, as a reversal or a new entry dated there.
"""

from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts import ledger
from accounts.errors import (
    InvalidPeriod,
    PeriodAlreadyClosed,
    PeriodNotClosed,
    PeriodNotFound,
    PeriodOverlaps,
)
from accounts.locks import advisory_lock
from accounts.models import Account, AccountingPeriod, AccountType, PeriodEvent


def create_period(name, start_date, end_date):
    if end_date < start_date:
        raise InvalidPeriod('end_date is before start_date.')
    try:
        # Its own savepoint: a refused insert must not poison the caller's transaction.
        with transaction.atomic():
            return AccountingPeriod.objects.create(name=name, start_date=start_date, end_date=end_date)
    except IntegrityError as error:
        if 'accounting_period_no_overlap' in str(error):
            raise PeriodOverlaps(f'{start_date} to {end_date} overlaps an existing period.')
        raise


def locked_period(period_id):
    """
    Wait for every posting in flight to finish, keep new ones out, and
    return the period. Must be called inside a transaction.
    """
    advisory_lock(ledger.PERIODS_LOCK)
    try:
        return AccountingPeriod.objects.select_for_update().get(pk=period_id)
    except AccountingPeriod.DoesNotExist:
        raise PeriodNotFound(period_id)


def retained_earnings_account(entity_id, currency):
    account, _ = Account.objects.get_or_create(
        entity_id=entity_id,
        code=f'RETAINED-{currency}',
        defaults={
            'name': f'Retained earnings ({currency})',
            'type': AccountType.EQUITY,
            'currency': currency,
        },
    )
    return account


def closing_line(account_id, net_debit, net_debit_base):
    """
    The line that brings a balance to zero, in the account's currency and in
    the base currency at once. The base amount is what the books carry, not
    the balance at today's rate: income earned in a foreign currency was
    recorded at the rates of the days it was earned.
    """
    same_sign = net_debit * net_debit_base >= 0
    base = abs(net_debit_base) if same_sign else 0
    if (net_debit or net_debit_base) > 0:
        return ledger.Line(account_id, 0, abs(net_debit), 0, base)
    return ledger.Line(account_id, abs(net_debit), 0, base, 0)


def income_transfer_lines(period):
    """
    The lines that bring every revenue and expense account to zero as of the
    end of the period, with the difference (the profit or loss) going to
    retained earnings, per entity and currency.
    """
    income_accounts = Account.objects.filter(type__in=[AccountType.REVENUE, AccountType.EXPENSE])
    lines = []
    results: dict[tuple[int, str], list[int]] = {}
    for account in ledger.with_line_totals(income_accounts.order_by('pk'), as_of=period.end_date):
        net_debit = account.debit_minor - account.credit_minor
        net_debit_base = account.debit_base - account.credit_base
        if net_debit == 0 and net_debit_base == 0:
            continue
        lines.append(closing_line(account.pk, net_debit, net_debit_base))
        result = results.setdefault((account.entity_id, account.currency), [0, 0])
        result[0] += net_debit
        result[1] += net_debit_base
    for (entity_id, currency), (net_debit, net_debit_base) in sorted(results.items()):
        if net_debit or net_debit_base:
            retained = retained_earnings_account(entity_id, currency)
            # The mirror of the closing lines: a net debit (a loss) is a debit to retained earnings.
            lines.append(closing_line(retained.pk, -net_debit, -net_debit_base))
    return lines


def close_period(period_id, closed_by=None, transfer_income=False):
    """
    Close the period. With transfer_income, first post the closing entry of
    a year end: revenue and expenses to zero, the result to retained earnings.
    """
    with transaction.atomic():
        period = locked_period(period_id)
        if period.is_closed:
            raise PeriodAlreadyClosed(f'Period "{period.name}" is already closed.')
        if transfer_income:
            lines = income_transfer_lines(period)
            if lines:
                # Posted while the period is still open: it is the period's last entry.
                period.closing_entry = ledger.post_entry(
                    lines,
                    memo=f'Close of {period.name}: income to retained earnings',
                    entry_date=period.end_date,
                    posted_by=closed_by,
                    # The close is a system operation: it sweeps every income
                    # account, whoever is allowed to post to each.
                    enforce_access=False,
                )
        period.closed_at = timezone.now()
        period.closed_by = closed_by
        period.save(update_fields=['closed_at', 'closed_by', 'closing_entry'])
        PeriodEvent.objects.create(period=period, action=PeriodEvent.Action.CLOSED, by=closed_by)
        return period


def reopen_period(period_id, reopened_by=None):
    """
    Reopen a closed period. If its close posted a closing entry, that entry
    is reversed inside the period, so the income accounts show their
    balances again.
    """
    with transaction.atomic():
        period = locked_period(period_id)
        if not period.is_closed:
            raise PeriodNotClosed(f'Period "{period.name}" is not closed.')
        closing_entry_id = period.closing_entry_id
        period.closed_at = None
        period.closed_by = None
        period.closing_entry = None
        period.save(update_fields=['closed_at', 'closed_by', 'closing_entry'])
        if closing_entry_id:
            ledger.reverse_entry(
                closing_entry_id,
                memo=f'Reopening of {period.name}: closing entry reversed',
                posted_by=reopened_by,
                entry_date=period.end_date,
                enforce_access=False,
            )
        PeriodEvent.objects.create(period=period, action=PeriodEvent.Action.REOPENED, by=reopened_by)
        return period
