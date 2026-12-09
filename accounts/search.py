from django.db.models import Exists, OuterRef, Q

from accounts.models import JournalEntry, JournalLine


def search_entries(q=None, account=None, amount_min=None, amount_max=None, date_from=None, date_to=None):
    """
    Journal entries that pass every filter given.

    `q` is a case-insensitive substring of the memo. `account` and the amount
    range are about the entry's lines and must hold for the same line: "an
    entry with a line on this account for between 100 and 200".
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
    if amount_min is not None or amount_max is not None:
        # One side of a line is always zero, so its amount is the other side.
        low = amount_min if amount_min is not None else 0
        high = amount_max if amount_max is not None else 2 ** 63 - 1
        lines = lines.filter(Q(debit_minor__range=(max(low, 1), high)) | Q(credit_minor__range=(max(low, 1), high)))
        filtered_by_line = True
    if filtered_by_line:
        # EXISTS, not a join: a join would return an entry once per matching line.
        entries = entries.filter(Exists(lines))
    return entries
