import datetime

import pytest
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from accounts import bank, ledger, tasks
from accounts.ledger import credit, debit
from accounts.models import Account, BankTransaction
from accounts.usecases import AccountNotFound, NotABankAccount, open_account, transfer

pytestmark = pytest.mark.django_db

TODAY = timezone.localdate()


def line(external_id, amount_minor, posted_on=TODAY, description='Card payment'):
    return {
        'external_id': external_id,
        'posted_on': posted_on,
        'amount_minor': amount_minor,
        'description': description,
    }


FEED = [line('bank-1', -10000), line('bank-2', 2500), line('bank-3', -99)]


@pytest.fixture
def sent_tasks(monkeypatch):
    """Record the tasks that are sent, without running them."""
    sent = []
    monkeypatch.setattr(tasks.match_bank_transactions, 'delay', sent.append)
    return sent


# Import


def test_import_stores_the_lines(casper, sent_tasks):
    imported = bank.import_bank_transactions(casper.pk, FEED)

    assert sorted(imported) == ['bank-1', 'bank-2', 'bank-3']
    stored = BankTransaction.objects.order_by('external_id')
    assert list(stored.values_list('bank_account_id', 'external_id', 'amount_minor')) == [
        (casper.pk, 'bank-1', -10000),
        (casper.pk, 'bank-2', 2500),
        (casper.pk, 'bank-3', -99),
    ]


def test_importing_the_same_bank_file_twice_adds_no_rows(casper, sent_tasks):
    bank.import_bank_transactions(casper.pk, FEED)

    imported = bank.import_bank_transactions(casper.pk, FEED)

    assert imported == []
    assert BankTransaction.objects.count() == 3


def test_an_overlapping_file_adds_only_the_new_lines(casper, sent_tasks):
    bank.import_bank_transactions(casper.pk, FEED)

    imported = bank.import_bank_transactions(casper.pk, FEED[1:] + [line('bank-4', 700)])

    assert imported == ['bank-4']
    assert BankTransaction.objects.count() == 4


def test_a_line_that_appears_twice_in_one_file_is_stored_once(casper, sent_tasks):
    imported = bank.import_bank_transactions(casper.pk, [line('bank-1', 500), line('bank-1', 500)])

    assert imported == ['bank-1']


def test_the_banks_id_is_unique_per_bank_account_only(casper, basil, sent_tasks):
    bank.import_bank_transactions(casper.pk, FEED)

    imported = bank.import_bank_transactions(basil.pk, FEED)

    assert len(imported) == 3
    with pytest.raises(IntegrityError, match='bank_transaction_unique_per_account'):
        with transaction.atomic():
            BankTransaction.objects.create(
                bank_account=casper,
                external_id='bank-1',
                posted_on=TODAY,
                amount_minor=1,
            )


def test_import_refuses_an_unknown_account_and_one_that_is_not_an_asset(casper):
    loan = Account.objects.create(name='Loan', type='liability')

    with pytest.raises(AccountNotFound):
        bank.import_bank_transactions(2**40, FEED)
    with pytest.raises(NotABankAccount):
        bank.import_bank_transactions(loan.pk, FEED)


# The task is sent on commit


def test_task_is_sent_once_the_import_commits(casper, sent_tasks, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        bank.import_bank_transactions(casper.pk, FEED)
        # Inside the transaction nothing has been sent.
        assert sent_tasks == []

    assert sent_tasks == [casper.pk]


def test_task_is_not_enqueued_when_the_transaction_rolls_back(casper, sent_tasks, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(RuntimeError):
            with transaction.atomic():
                bank.import_bank_transactions(casper.pk, FEED)
                raise RuntimeError('the request failed after the import')

    assert sent_tasks == []
    assert not BankTransaction.objects.exists()


def test_no_task_is_sent_when_nothing_was_new(casper, sent_tasks, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        bank.import_bank_transactions(casper.pk, FEED)
    with django_capture_on_commit_callbacks(execute=True):
        bank.import_bank_transactions(casper.pk, FEED)

    assert sent_tasks == [casper.pk]


# Matching


def matches():
    return dict(BankTransaction.objects.values_list('external_id', 'matched_entry_id'))


def test_the_task_matches_bank_lines_to_entries_by_amount_side_and_date(
    casper, basil, django_capture_on_commit_callbacks
):
    out = transfer(casper.pk, basil.pk, 10000).entry  # money out of Casper
    back = transfer(basil.pk, casper.pk, 2500).entry  # money in

    # The task runs in process here, after the commit, as a worker would.
    with django_capture_on_commit_callbacks(execute=True):
        bank.import_bank_transactions(casper.pk, FEED)

    assert matches() == {'bank-1': out.pk, 'bank-2': back.pk, 'bank-3': None}


def test_matching_ignores_entries_outside_the_date_window(casper, basil):
    fees = Account.objects.create(name='Fees', type='expense')
    old = ledger.post_entry(
        [debit(fees.pk, 300), credit(casper.pk, 300)],
        memo='Fee',
        entry_date=TODAY - datetime.timedelta(days=4),
    )
    near = ledger.post_entry(
        [debit(fees.pk, 300), credit(casper.pk, 300)],
        memo='Fee',
        entry_date=TODAY - datetime.timedelta(days=3),
    )
    BankTransaction.objects.create(bank_account=casper, external_id='fee', posted_on=TODAY, amount_minor=-300)

    assert bank.match_bank_transactions(casper.pk) == 1

    assert matches() == {'fee': near.pk}
    assert old.pk != near.pk


def test_an_entry_explains_at_most_one_bank_line(casper, basil):
    entry = transfer(casper.pk, basil.pk, 500).entry
    for external_id in ('first', 'second'):
        BankTransaction.objects.create(
            bank_account=casper,
            external_id=external_id,
            posted_on=TODAY,
            amount_minor=-500,
        )

    assert bank.match_bank_transactions(casper.pk) == 1
    # Running it again, as a redelivered task would, changes nothing.
    assert bank.match_bank_transactions(casper.pk) == 0

    assert matches() == {'first': entry.pk, 'second': None}


# The endpoint


def import_url(account):
    return reverse('account-bank-transactions', kwargs={'pk': account.pk})


def test_import_endpoint_reports_new_lines_and_duplicates(api_client, casper):
    payload = {'transactions': [{**item, 'posted_on': item['posted_on'].isoformat()} for item in FEED]}

    first = api_client.post(import_url(casper), payload)
    second = api_client.post(import_url(casper), payload)

    assert first.status_code == status.HTTP_200_OK
    assert first.data == {'received': 3, 'imported': 3, 'duplicates': 0}
    assert second.data == {'received': 3, 'imported': 0, 'duplicates': 3}


@pytest.mark.parametrize(
    'payload',
    [
        {},
        {'transactions': []},
        {'transactions': [{'external_id': 'a', 'posted_on': '2026-12-09'}]},
        {'transactions': [{'external_id': 'a', 'posted_on': '2026-12-09', 'amount_minor': 0}]},
        {'transactions': [{'external_id': '', 'posted_on': '2026-12-09', 'amount_minor': 5}]},
        {'transactions': [{'external_id': 'a', 'posted_on': 'today', 'amount_minor': 5}]},
    ],
)
def test_import_endpoint_refuses_a_malformed_body(api_client, casper, payload):
    response = api_client.post(import_url(casper), payload)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not BankTransaction.objects.exists()


def test_import_endpoint_refusals(api_client, casper):
    loan = open_account('Loan', type='liability')
    payload = {'transactions': [{'external_id': 'a', 'posted_on': '2026-12-09', 'amount_minor': 5}]}

    response = api_client.post(import_url(loan), payload)
    assert (response.status_code, response.data['code']) == (422, 'not_a_bank_account')

    response = api_client.post(reverse('account-bank-transactions', kwargs={'pk': 2**40}), payload)
    assert (response.status_code, response.data['code']) == (404, 'account_not_found')
