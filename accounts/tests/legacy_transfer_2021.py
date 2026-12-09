"""
TEST-ONLY. The application must never import this module.

A port of the transfer algorithm of the 2021 prototype
(TransferBalance.execute in accounts/usecases.py at tag v2021-prototype),
kept so that test_concurrency.py can show what that algorithm does when two
requests interleave.

Kept as it was, because it is what makes the algorithm unsafe:

1. both accounts are read before the transaction starts, without locks;
2. the funds check, `> 0`, runs on those copies;
3. the transaction wraps only the two writes;
4. each write saves the whole row from the copy read in step 1.

Different from 2021: the balance is an integer of minor units, because the
float column no longer exists, and the rows are saved with save() instead
of through AccountSerializer, which ended in the same whole-row save().
`pause` is new. A test passes a callable that holds the transfer between
its read and its write, so the interleaving is forced and not left to luck.
"""

from django.db import transaction

from accounts.models import Account


class LegacyInsufficientFunds(Exception):
    pass


def legacy_transfer(from_account_id, to_account_id, amount_minor, pause=lambda: None):
    from_account = Account.objects.get(pk=from_account_id)
    to_account = Account.objects.get(pk=to_account_id)

    if from_account.balance_minor - amount_minor > 0:
        pause()
        with transaction.atomic():
            from_account.balance_minor = from_account.balance_minor - amount_minor
            to_account.balance_minor = to_account.balance_minor + amount_minor
            from_account.save()
            to_account.save()
            return True
    else:
        raise LegacyInsufficientFunds('Not enough funds on source account')
