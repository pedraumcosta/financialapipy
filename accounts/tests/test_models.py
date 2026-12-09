import pytest
from django.db import IntegrityError, transaction
from django.db.models import F, ProtectedError

from accounts.models import Account, Transfer

pytestmark = pytest.mark.django_db


def test_account():
    Account.objects.create(name='Casper', balance_minor=100000)
    Account.objects.create(name='Basil', balance_minor=65025)

    casper = Account.objects.get(name='Casper')
    basil = Account.objects.get(name='Basil')
    assert casper.balance_minor == 100000
    assert basil.balance_minor == 65025


def test_find_by_name_returns_the_matching_account():
    john = Account.objects.create(name='john.smith', balance_minor=200000)
    Account.objects.create(name='jane.smith', balance_minor=50000)

    assert list(Account.objects.find_by_name('john.smith')) == [john]


def test_find_by_name_returns_nothing_for_an_unknown_name():
    Account.objects.create(name='john.smith', balance_minor=200000)

    assert list(Account.objects.find_by_name('nobody')) == []


def test_database_refuses_a_negative_balance():
    account = Account.objects.create(name='Casper', balance_minor=100)

    # update() skips model validation, so only the constraint can refuse this.
    with pytest.raises(IntegrityError, match='account_balance_minor_non_negative'):
        with transaction.atomic():
            Account.objects.filter(pk=account.pk).update(balance_minor=F('balance_minor') - 101)

    account.refresh_from_db()
    assert account.balance_minor == 100


@pytest.mark.parametrize('amount_minor', [0, -100])
def test_database_refuses_a_transfer_that_is_not_positive(amount_minor):
    casper = Account.objects.create(name='Casper')
    basil = Account.objects.create(name='Basil')

    with pytest.raises(IntegrityError, match='transfer_amount_minor_positive'):
        Transfer.objects.create(
            from_account=casper, to_account=basil, amount_minor=amount_minor, currency='USD'
        )


def test_database_refuses_a_transfer_to_the_same_account():
    casper = Account.objects.create(name='Casper')

    with pytest.raises(IntegrityError, match='transfer_accounts_differ'):
        Transfer.objects.create(
            from_account=casper, to_account=casper, amount_minor=100, currency='USD'
        )


def test_an_account_named_in_a_transfer_cannot_be_deleted():
    casper = Account.objects.create(name='Casper')
    basil = Account.objects.create(name='Basil')
    Transfer.objects.create(from_account=casper, to_account=basil, amount_minor=100, currency='USD')

    with pytest.raises(ProtectedError):
        casper.delete()
    with pytest.raises(ProtectedError):
        basil.delete()
