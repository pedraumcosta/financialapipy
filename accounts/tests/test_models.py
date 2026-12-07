import pytest
from accounts.models import Account

pytestmark = pytest.mark.django_db


def test_account():
    Account.objects.create(name='Casper', balance=1000.0)
    Account.objects.create(name='Basil', balance=650.25)

    casper = Account.objects.get(name='Casper')
    basil = Account.objects.get(name='Basil')
    assert casper.get_balance() == 1000.0
    assert basil.get_balance() == 650.25


def test_find_by_name_returns_the_matching_account():
    john = Account.objects.create(name='john.smith', balance=2000)
    Account.objects.create(name='jane.smith', balance=500)

    assert list(Account.objects.find_by_name('john.smith')) == [john]


def test_find_by_name_returns_nothing_for_an_unknown_name():
    Account.objects.create(name='john.smith', balance=2000)

    assert list(Account.objects.find_by_name('nobody')) == []
