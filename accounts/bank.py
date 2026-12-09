"""
Bank feeds: importing a bank's lines for an account, and matching them to
journal entries.
"""

import datetime

from django.db import connection, transaction

from accounts.errors import AccountNotFound, NotABankAccount
from accounts.locks import advisory_lock
from accounts.models import Account, AccountType, BankTransaction, JournalLine

MATCH_WINDOW = datetime.timedelta(days=3)

# One statement, whatever the size of the file. A line the table already has
# for this account is skipped by the unique constraint, as is a line that
# appears twice in the file. RETURNING lists exactly the rows that were
# inserted, which bulk_create(ignore_conflicts=True) cannot report.
INSERT_NEW_LINES = """
    INSERT INTO bank_transaction
        (bank_account_id, external_id, posted_on, amount_minor, description, created_at)
    SELECT %s, line.external_id, line.posted_on, line.amount_minor, line.description, now()
    FROM unnest(%s::text[], %s::date[], %s::bigint[], %s::text[])
        AS line (external_id, posted_on, amount_minor, description)
    ON CONFLICT (bank_account_id, external_id) DO NOTHING
    RETURNING external_id
"""


def import_bank_transactions(bank_account_id, lines):
    """
    Store the lines of a bank feed that are not stored yet, and return the
    external ids that were new. Sending the same feed again stores nothing.
    When anything was new, matching is queued to run after the commit.
    """
    from accounts.tasks import match_bank_transactions

    with transaction.atomic():
        try:
            account = Account.objects.get(pk=bank_account_id)
        except Account.DoesNotExist:
            raise AccountNotFound(bank_account_id)
        if account.type != AccountType.ASSET:
            raise NotABankAccount(f'Account {account.pk} is a {account.type} account.')

        with connection.cursor() as cursor:
            cursor.execute(
                INSERT_NEW_LINES,
                [
                    account.pk,
                    [line['external_id'] for line in lines],
                    [line['posted_on'] for line in lines],
                    [line['amount_minor'] for line in lines],
                    [line.get('description', '') for line in lines],
                ],
            )
            imported = [row[0] for row in cursor.fetchall()]

        if imported:
            # Not .delay() here: a worker could pick the task up before this
            # transaction commits and find no rows, or the transaction could
            # roll back and leave a task for lines that do not exist.
            transaction.on_commit(lambda: match_bank_transactions.delay(account.pk))
        return imported


def match_bank_transactions(bank_account_id):
    """
    Match each unmatched bank line of the account to a journal entry: a line
    on the same account, for the same amount on the right side, dated within
    three days of the bank's date, and not yet matched to another bank line.
    Returns the number matched. Running it again matches nothing twice.
    """
    matched = 0
    with transaction.atomic():
        # One matcher per bank account at a time. Two would read the same
        # free entry and the second would fail on the unique constraint.
        advisory_lock(f'bank-match:{bank_account_id}')
        unmatched = BankTransaction.objects.filter(
            bank_account_id=bank_account_id,
            matched_entry__isnull=True,
        ).order_by('posted_on', 'pk')
        for bank_line in unmatched:
            if bank_line.amount_minor > 0:
                side = {'debit_minor': bank_line.amount_minor}
            else:
                side = {'credit_minor': -bank_line.amount_minor}
            journal_line = (
                JournalLine.objects.filter(
                    account_id=bank_account_id,
                    entry__entry_date__range=(
                        bank_line.posted_on - MATCH_WINDOW,
                        bank_line.posted_on + MATCH_WINDOW,
                    ),
                    entry__bank_transaction__isnull=True,
                    **side,
                )
                .order_by('entry__entry_date', 'entry_id')
                .first()
            )
            if journal_line:
                bank_line.matched_entry_id = journal_line.entry_id
                bank_line.save(update_fields=['matched_entry'])
                matched += 1
    return matched
