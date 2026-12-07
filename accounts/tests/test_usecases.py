import pytest
from accounts.models import Account
from accounts.usecases import (
    TransferBalance,
    AccountNotFoundError, BusinessException
)

pytestmark = pytest.mark.django_db


def test_regular_transfer():
    casper = Account.objects.create(name='Casper', balance_minor=100000)
    basil = Account.objects.create(name='Basil', balance_minor=65025)
    use_case = TransferBalance(from_account_id=casper.pk, to_account_id=basil.pk, amount=10000)

    assert use_case.execute() is True
    assert Account.objects.get(name='Casper').balance_minor == 90000
    assert Account.objects.get(name='Basil').balance_minor == 75025


def test_transfer_with_invalid_from_account():
    basil = Account.objects.create(name='Basil', balance_minor=65025)
    use_case = TransferBalance(from_account_id=basil.pk + 1, to_account_id=basil.pk, amount=10000)

    with pytest.raises(AccountNotFoundError, match='Account not found'):
        use_case.execute()


def test_transfer_with_invalid_to_account():
    basil = Account.objects.create(name='Basil', balance_minor=65025)
    use_case = TransferBalance(from_account_id=basil.pk, to_account_id=basil.pk + 1, amount=10000)

    with pytest.raises(AccountNotFoundError, match='Account not found'):
        use_case.execute()


def test_not_enough_funds_in_from_account():
    casper = Account.objects.create(name='Casper', balance_minor=100000)
    basil = Account.objects.create(name='Basil', balance_minor=65025)
    use_case = TransferBalance(from_account_id=casper.pk, to_account_id=basil.pk, amount=200000)

    with pytest.raises(BusinessException, match='Not enough funds on source account'):
        use_case.execute()
