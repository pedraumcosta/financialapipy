import pytest
from accounts.models import Account, Transfer
from accounts.usecases import (
    AccountNotFound,
    CurrencyMismatch,
    InsufficientFunds,
    InvalidAmount,
    SameAccount,
    transfer,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def casper():
    return Account.objects.create(name='Casper', balance_minor=100000)


@pytest.fixture
def basil():
    return Account.objects.create(name='Basil', balance_minor=65025)


def balances(*accounts):
    return [Account.objects.get(pk=account.pk).balance_minor for account in accounts]


def test_transfer_moves_the_money_and_records_it(casper, basil):
    record = transfer(casper.pk, basil.pk, 10000)

    assert balances(casper, basil) == [90000, 75025]
    assert Transfer.objects.get() == record
    assert record.from_account == casper
    assert record.to_account == basil
    assert record.amount_minor == 10000
    assert record.currency == 'USD'


def test_transfer_of_the_exact_balance_empties_the_account(casper, basil):
    transfer(casper.pk, basil.pk, 100000)

    assert balances(casper, basil) == [0, 165025]


def test_transfer_refuses_more_than_the_balance(casper, basil):
    with pytest.raises(InsufficientFunds):
        transfer(casper.pk, basil.pk, 100001)

    assert balances(casper, basil) == [100000, 65025]
    assert not Transfer.objects.exists()


def test_transfer_refuses_an_unknown_source(basil):
    with pytest.raises(AccountNotFound, match=f'Account {basil.pk + 1} does not exist'):
        transfer(basil.pk + 1, basil.pk, 10000)

    assert balances(basil) == [65025]


def test_transfer_refuses_an_unknown_destination(basil):
    with pytest.raises(AccountNotFound, match=f'Account {basil.pk + 1} does not exist'):
        transfer(basil.pk, basil.pk + 1, 10000)

    assert balances(basil) == [65025]


def test_transfer_refuses_the_same_account(casper):
    with pytest.raises(SameAccount):
        transfer(casper.pk, casper.pk, 10000)

    assert balances(casper) == [100000]


def test_transfer_refuses_accounts_in_different_currencies(casper):
    euros = Account.objects.create(name='Euros', balance_minor=0, currency='EUR')

    with pytest.raises(CurrencyMismatch):
        transfer(casper.pk, euros.pk, 10000)

    assert balances(casper, euros) == [100000, 0]
    assert not Transfer.objects.exists()


@pytest.mark.parametrize('amount_minor', [0, -10000, 100.5, '10000', None])
def test_transfer_refuses_an_amount_that_is_not_a_positive_integer(casper, basil, amount_minor):
    with pytest.raises(InvalidAmount):
        transfer(casper.pk, basil.pk, amount_minor)

    assert balances(casper, basil) == [100000, 65025]


def test_transfer_changes_nothing_if_it_cannot_be_recorded(casper, basil, monkeypatch):
    def fail(**kwargs):
        raise RuntimeError('insert failed')

    monkeypatch.setattr(Transfer.objects, 'create', fail)

    with pytest.raises(RuntimeError):
        transfer(casper.pk, basil.pk, 10000)

    assert balances(casper, basil) == [100000, 65025]
