from celery import shared_task

from accounts import bank


@shared_task
def match_bank_transactions(bank_account_id):
    # Safe to run twice or late: it only looks at lines that are still
    # unmatched, so a redelivered task finds nothing left to do.
    return bank.match_bank_transactions(bank_account_id)
