"""
Transfers under concurrency.

Every test runs real transactions, one thread and one database connection
per transfer. The interleavings are forced with barriers and events, and by
asking PostgreSQL which sessions are waiting for a lock; nothing depends on
timing.
"""
import threading
import time

import pytest
from django.db import connection, transaction
from django.db.models import Sum

from accounts.ledger import accounts_out_of_balance
from accounts.models import Account, AccountType, Transfer
from accounts.tests.legacy_transfer_2021 import legacy_transfer
from accounts.usecases import InsufficientFunds, open_account, transfer

pytestmark = pytest.mark.django_db(transaction=True)

# Seconds. Every wait is bounded, so a regression fails instead of hanging.
TIMEOUT = 10


class Worker(threading.Thread):
    """Calls a function on its own database connection and keeps the outcome."""

    def __init__(self, function, *arguments):
        super().__init__(daemon=True)
        self.function = function
        self.arguments = arguments
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = self.function(*self.arguments)
        except Exception as error:
            self.error = error
        finally:
            connection.close()


def start_all(workers):
    for worker in workers:
        worker.start()


def join_all(workers):
    for worker in workers:
        worker.join(TIMEOUT)
    assert not any(worker.is_alive() for worker in workers)


def wait_for_blocked_sessions(count):
    """Return once PostgreSQL reports `count` sessions waiting for a lock."""
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0] == count:
                return
        time.sleep(0.01)
    pytest.fail(f'never saw {count} sessions waiting for a lock')


def balances(*accounts):
    return [Account.objects.get(pk=account.pk).balance_minor for account in accounts]


def total_money():
    assets = Account.objects.filter(type=AccountType.ASSET)
    return assets.aggregate(total=Sum('balance_minor'))['total']


# The 2021 algorithm

def test_2021_algorithm_creates_money_when_two_transfers_interleave():
    source = Account.objects.create(name='Source', balance_minor=1000)
    first = Account.objects.create(name='First')
    second = Account.objects.create(name='Second')
    both_have_read = threading.Barrier(2, timeout=TIMEOUT)

    # Each transfer reads the balance and passes the funds check, then waits
    # at the barrier until the other has done the same. Then both write.
    workers = [
        Worker(legacy_transfer, source.pk, first.pk, 600, both_have_read.wait),
        Worker(legacy_transfer, source.pk, second.pk, 600, both_have_read.wait),
    ]
    start_all(workers)
    join_all(workers)

    # 1,200 left an account that held 1,000, and 400 is still in it.
    assert [worker.result for worker in workers] == [True, True]
    assert balances(source, first, second) == [400, 600, 600]
    assert total_money() == 1600


def test_2021_algorithm_reports_twenty_transfers_and_applies_one():
    source = Account.objects.create(name='Source', balance_minor=1000)
    destination = Account.objects.create(name='Destination')
    all_have_read = threading.Barrier(20, timeout=TIMEOUT)

    workers = [
        Worker(legacy_transfer, source.pk, destination.pk, 100, all_have_read.wait)
        for _ in range(20)
    ]
    start_all(workers)
    join_all(workers)

    # All twenty report success; every one wrote the same two rows.
    assert [worker.result for worker in workers] == [True] * 20
    assert balances(source, destination) == [900, 100]


# The current use case

def test_second_transfer_waits_for_the_first_and_is_then_refused():
    source = open_account('Source', balance_minor=1000)
    first = open_account('First')
    second = open_account('Second')
    in_flight = threading.Event()
    commit = threading.Event()

    def transfer_and_hold_the_commit():
        with transaction.atomic():
            record = transfer(source.pk, first.pk, 600)
            in_flight.set()
            commit.wait(TIMEOUT)
        return record

    # The same interleaving as in the first test: the second transfer starts
    # while the first is between its read and its commit. Here the first has
    # locked the source row, so the second cannot read it yet.
    holder = Worker(transfer_and_hold_the_commit)
    waiter = Worker(transfer, source.pk, second.pk, 600)
    try:
        holder.start()
        assert in_flight.wait(TIMEOUT)
        waiter.start()
        wait_for_blocked_sessions(1)
        assert balances(source, first, second) == [1000, 0, 0]
    finally:
        commit.set()
        join_all([holder, waiter])

    assert holder.error is None
    assert isinstance(waiter.error, InsufficientFunds)
    assert balances(source, first, second) == [400, 600, 0]
    assert total_money() == 1000
    assert Transfer.objects.count() == 1
    assert accounts_out_of_balance() == []


def test_twenty_concurrent_transfers_fund_exactly_ten():
    source = open_account('Source', balance_minor=1000)
    destination = open_account('Destination')
    start = threading.Barrier(20, timeout=TIMEOUT)

    def transfer_when_all_are_ready():
        start.wait()
        return transfer(source.pk, destination.pk, 100)

    workers = [Worker(transfer_when_all_are_ready) for _ in range(20)]
    start_all(workers)
    join_all(workers)

    succeeded = [worker for worker in workers if worker.error is None]
    refused = [worker for worker in workers if isinstance(worker.error, InsufficientFunds)]
    assert (len(succeeded), len(refused)) == (10, 10)
    assert balances(source, destination) == [0, 1000]
    assert Transfer.objects.count() == 10
    assert Transfer.objects.aggregate(total=Sum('amount_minor'))['total'] == 1000
    assert accounts_out_of_balance() == []


def test_opposite_transfers_wait_for_the_same_row_and_do_not_deadlock():
    low = open_account('Low', balance_minor=1000)
    high = open_account('High', balance_minor=1000)
    assert low.pk < high.pk
    locked = threading.Event()
    release = threading.Event()

    def hold_the_lock_on_low():
        with transaction.atomic():
            Account.objects.select_for_update().get(pk=low.pk)
            locked.set()
            release.wait(TIMEOUT)

    blocker = Worker(hold_the_lock_on_low)
    there = Worker(transfer, low.pk, high.pk, 300)
    back = Worker(transfer, high.pk, low.pk, 200)
    try:
        blocker.start()
        assert locked.wait(TIMEOUT)
        start_all([there, back])
        wait_for_blocked_sessions(2)
        # Both transfers are waiting for `low` and neither holds `high`. If
        # each locked its own source first, `back` would hold `high` now and
        # this would raise; once `low` was free the two could then deadlock.
        with transaction.atomic():
            Account.objects.select_for_update(nowait=True).get(pk=high.pk)
    finally:
        release.set()
        join_all([blocker, there, back])

    assert (there.error, back.error) == (None, None)
    assert balances(low, high) == [900, 1100]
    assert Transfer.objects.count() == 2
