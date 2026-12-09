from django.db.models import Exists, OuterRef, Q

from accounts.models import Account, BankMatchItem, JournalEntry, JournalLine


def search_entries(
    q=None,
    account=None,
    amount_min=None,
    amount_max=None,
    date_from=None,
    date_to=None,
    account_name=None,
    bank_description=None,
):
    """
    Journal entries that pass every filter given.

    `q` is a case-insensitive substring of the memo. `account` and the amount
    range are about the entry's lines and must hold for the same line: "an
    entry with a line on this account for between 100 and 200".

    `account_name` is a substring of the name or code of an account the
    entry touches; like `account`, it shares the line with the amount range.
    `bank_description` is a substring of the description of a bank line the
    entry is matched to. Each is its own filter, combined with AND, so that
    `q` alone can still be answered from the index on the memo.
    """
    entries = JournalEntry.objects.all()
    if q:
        entries = entries.filter(memo__icontains=q)
    if date_from:
        entries = entries.filter(entry_date__gte=date_from)
    if date_to:
        entries = entries.filter(entry_date__lte=date_to)

    lines = JournalLine.objects.filter(entry=OuterRef('pk'))
    filtered_by_line = False
    if account is not None:
        lines = lines.filter(account_id=account)
        filtered_by_line = True
    if account_name:
        # The chart of accounts is small: find the accounts first, then the lines on them.
        named = Account.objects.filter(Q(name__icontains=account_name) | Q(code__icontains=account_name))
        lines = lines.filter(account_id__in=list(named.values_list('pk', flat=True)))
        filtered_by_line = True
    if amount_min is not None or amount_max is not None:
        # One side of a line is always zero, so its amount is the other side.
        low = amount_min if amount_min is not None else 0
        high = amount_max if amount_max is not None else 2**63 - 1
        lines = lines.filter(Q(debit_minor__range=(max(low, 1), high)) | Q(credit_minor__range=(max(low, 1), high)))
        filtered_by_line = True
    if filtered_by_line:
        # EXISTS, not a join: a join would return an entry once per matching line.
        entries = entries.filter(Exists(lines))
    if bank_description:
        matched_to_such_a_line = BankMatchItem.objects.filter(
            entry=OuterRef('pk'),
            active=True,
            match__items__bank_transaction__description__icontains=bank_description,
        )
        entries = entries.filter(Exists(matched_to_such_a_line))
    return entries
