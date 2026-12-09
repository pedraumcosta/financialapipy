"""
The shape of the API: who may call it, how lists page, how the journal is
read, posted to, reversed and searched.
"""

import datetime

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from accounts import ledger
from accounts.ledger import credit, debit
from accounts.models import Account, BankTransaction, JournalEntry
from accounts.search import search_entries
from accounts.tests.conftest import client_for, make_user
from accounts.usecases import open_account, transfer

pytestmark = pytest.mark.django_db

TODAY = timezone.localdate()


def transfer_payload(casper, basil, amount_minor=100):
    return {'from_account': casper.pk, 'to_account': basil.pk, 'amount_minor': amount_minor}


def ids(response):
    return [row['id'] for row in response.data['results']]


# Authentication and permissions

READ_ROUTES = ['account-list', 'transfer-list', 'entry-list', 'trial-balance']


@pytest.mark.parametrize('route', READ_ROUTES)
def test_unauthenticated_request_is_401(anonymous_client, route):
    response = anonymous_client.get(reverse(route))

    assert response.status_code == 401
    assert response.headers['WWW-Authenticate'] == 'Token'


def test_unauthenticated_post_is_401_and_moves_nothing(anonymous_client, casper, basil):
    response = anonymous_client.post(reverse('transfer-list'), transfer_payload(casper, basil))

    assert response.status_code == 401
    assert Account.objects.get(pk=casper.pk).balance_minor == 100000


def test_a_token_authenticates(casper, basil):
    token = Token.objects.create(user=make_user('script', 'post_entries'))
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')

    assert client.get(reverse('account-list')).status_code == 200
    assert client.post(reverse('transfer-list'), transfer_payload(casper, basil)).status_code == 201

    client.credentials(HTTP_AUTHORIZATION='Token not-a-token')
    assert client.get(reverse('account-list')).status_code == 401


@pytest.mark.parametrize('route', READ_ROUTES)
def test_read_only_user_can_read(reader_client, casper, route):
    assert reader_client.get(reverse(route)).status_code == 200


def test_read_only_user_cannot_post_a_transfer(reader_client, casper, basil):
    response = reader_client.post(reverse('transfer-list'), transfer_payload(casper, basil))

    assert response.status_code == 403
    assert Account.objects.get(pk=casper.pk).balance_minor == 100000


def test_read_only_user_cannot_write_anything(reader_client, casper, basil):
    entry = transfer(casper.pk, basil.pk, 100).entry
    account = reverse('account-detail', kwargs={'pk': casper.pk})
    attempts = [
        reader_client.post(reverse('account-list'), {'name': 'New'}),
        reader_client.put(account, {'name': 'Renamed'}),
        reader_client.delete(account),
        reader_client.post(reverse('entry-list'), {'memo': 'x', 'lines': []}),
        reader_client.post(reverse('entry-reversal', kwargs={'pk': entry.pk})),
        reader_client.post(reverse('account-bank-transactions', kwargs={'pk': casper.pk}), {}),
    ]

    assert [response.status_code for response in attempts] == [403] * 6


def test_posting_and_reversing_are_separate_permissions(casper, basil):
    preparer = client_for(make_user('preparer', 'post_entries'))
    approver = client_for(make_user('approver', 'reverse_entries'))
    entry_id = preparer.post(reverse('transfer-list'), transfer_payload(casper, basil)).data['entry']
    reversal = reverse('entry-reversal', kwargs={'pk': entry_id})

    assert preparer.post(reversal).status_code == 403
    assert approver.post(reverse('transfer-list'), transfer_payload(casper, basil)).status_code == 403
    assert approver.post(reversal).status_code == 201


# Paths


def test_paths_work_with_and_without_a_trailing_slash(api_client, casper):
    for path in (
        '/api/v1/accounts',
        '/api/v1/accounts/',
        f'/api/v1/accounts/{casper.pk}',
        f'/api/v1/accounts/{casper.pk}/',
        '/api/v1/entries',
        '/api/v1/transfers/',
    ):
        assert api_client.get(path).status_code == 200, path


def test_an_id_that_is_not_a_number_is_404(api_client):
    assert api_client.get('/api/v1/accounts/casper').status_code == 404
    assert api_client.get('/api/v1/entries/1;drop').status_code == 404


# Pagination


def test_list_endpoints_are_paginated_and_stable_under_inserts(api_client, casper, basil):
    for _ in range(5):
        transfer(casper.pk, basil.pk, 100)

    first = api_client.get(reverse('transfer-list'), {'page_size': 2})
    assert set(first.data) == {'next', 'previous', 'results'}
    assert first.data['previous'] is None
    seen = ids(first)

    # New rows arrive while the client is between pages. With OFFSET they
    # would push two rows it has already seen onto its next page.
    for _ in range(2):
        transfer(casper.pk, basil.pk, 100)

    url = first.data['next']
    while url:
        page = api_client.get(url)
        seen += ids(page)
        url = page.data['next']

    # Newest first, every one of the five original rows once, none twice.
    assert seen == sorted(seen, reverse=True)
    assert len(seen) == len(set(seen)) == 5


def test_page_size_is_capped(api_client):
    for number in range(205):
        Account.objects.create(name=f'Account {number}')

    assert len(api_client.get(reverse('account-list')).data['results']) == 50
    assert len(api_client.get(reverse('account-list'), {'page_size': 1000}).data['results']) == 200


def test_transfers_can_be_read(api_client, casper, basil):
    record = transfer(casper.pk, basil.pk, 100)

    response = api_client.get(reverse('transfer-detail', kwargs={'pk': record.pk}))

    assert response.data['entry'] == record.entry_id
    assert api_client.get(reverse('transfer-detail', kwargs={'pk': 2**40})).status_code == 404


# The journal


def test_an_entry_is_read_with_its_lines(api_client, casper, basil):
    entry = transfer(casper.pk, basil.pk, 100).entry

    response = api_client.get(reverse('entry-detail', kwargs={'pk': entry.pk}))

    assert response.status_code == 200
    assert response.data['memo'] == entry.memo
    assert (response.data['reverses'], response.data['reversed_by']) == (None, None)
    lines = [(line['account'], line['debit_minor'], line['credit_minor']) for line in response.data['lines']]
    assert sorted(lines) == sorted([(basil.pk, 100, 0), (casper.pk, 0, 100)])

    missing = api_client.get(reverse('entry-detail', kwargs={'pk': 2**40}))
    assert (missing.status_code, missing.data['code']) == (404, 'entry_not_found')


def test_entry_list_runs_a_constant_number_of_queries(api_client, casper, basil, django_assert_num_queries):
    def fill(count):
        for _ in range(count):
            ledger.reverse_entry(transfer(casper.pk, basil.pk, 100).entry_id)

    fill(2)
    # The page of entries with their reversals, then the lines of all of them.
    with django_assert_num_queries(2):
        few = api_client.get(reverse('entry-list'))
    fill(10)
    with django_assert_num_queries(2):
        many = api_client.get(reverse('entry-list'))

    assert len(many.data['results']) > len(few.data['results'])
    assert all(len(entry['lines']) == 2 for entry in many.data['results'])


def test_post_an_entry(api_client, casper):
    rent = open_account('Rent', type='expense', code='6100')
    payload = {
        'memo': 'December rent',
        'entry_date': '2026-12-01',
        'lines': [
            {'account': rent.pk, 'debit_minor': 120000 - 20001},
            {'account': casper.pk, 'credit_minor': 120000 - 20001},
        ],
    }

    response = api_client.post(reverse('entry-list'), payload)

    assert response.status_code == 201
    assert (response.data['memo'], response.data['entry_date']) == ('December rent', '2026-12-01')
    assert len(response.data['lines']) == 2
    assert Account.objects.get(pk=rent.pk).balance_minor == 99999
    assert Account.objects.get(pk=casper.pk).balance_minor == 1


@pytest.mark.parametrize(
    'lines, status_code, code',
    [
        ([(100, 0), (0, 99)], 422, 'unbalanced_entry'),
        ([(100, 100), (0, 100)], 422, 'invalid_entry'),
        ([(100, 0)], 422, 'invalid_entry'),
        ([(200000, 0), (0, 200000)], 409, 'insufficient_funds'),
    ],
)
def test_post_an_entry_that_a_rule_refuses(api_client, casper, basil, lines, status_code, code):
    entries = JournalEntry.objects.count()
    # Casper is credited: 200,000 is more than it holds.
    accounts = [basil.pk, casper.pk]
    payload = {
        'memo': 'Refused',
        'lines': [
            {'account': account, 'debit_minor': debit_minor, 'credit_minor': credit_minor}
            for account, (debit_minor, credit_minor) in zip(accounts, lines, strict=False)
        ],
    }

    response = api_client.post(reverse('entry-list'), payload)

    assert (response.status_code, response.data['code']) == (status_code, code)
    assert JournalEntry.objects.count() == entries


@pytest.mark.parametrize(
    'payload',
    [
        {},
        {'memo': 'No lines', 'lines': []},
        {'memo': '', 'lines': [{'account': 1, 'debit_minor': 1}, {'account': 2, 'credit_minor': 1}]},
        {'memo': 'Bad', 'lines': [{'account': 'cash', 'debit_minor': 1}, {'account': 2, 'credit_minor': 1}]},
        {'memo': 'Bad', 'lines': [{'account': 1, 'debit_minor': 1.5}, {'account': 2, 'credit_minor': 1}]},
    ],
)
def test_post_an_entry_with_a_malformed_body(api_client, payload):
    assert api_client.post(reverse('entry-list'), payload).status_code == 400


def test_the_journal_has_no_put_and_no_delete(api_client, casper, basil):
    url = reverse('entry-detail', kwargs={'pk': transfer(casper.pk, basil.pk, 100).entry_id})

    assert api_client.put(url, {'memo': 'Rewritten'}).status_code == 405
    assert api_client.patch(url, {'memo': 'Rewritten'}).status_code == 405
    assert api_client.delete(url).status_code == 405


def test_reversal_endpoint(api_client, casper, basil):
    entry = transfer(casper.pk, basil.pk, 100).entry
    url = reverse('entry-reversal', kwargs={'pk': entry.pk})

    response = api_client.post(url, {'memo': 'Sent to the wrong account'})

    assert response.status_code == 201
    assert (response.data['reverses'], response.data['memo']) == (entry.pk, 'Sent to the wrong account')
    assert Account.objects.get(pk=casper.pk).balance_minor == 100000
    original = api_client.get(reverse('entry-detail', kwargs={'pk': entry.pk}))
    assert original.data['reversed_by'] == response.data['id']

    again = api_client.post(url)
    assert (again.status_code, again.data['code']) == (409, 'entry_already_reversed')
    missing = api_client.post(reverse('entry-reversal', kwargs={'pk': 2**40}))
    assert (missing.status_code, missing.data['code']) == (404, 'entry_not_found')


def test_reversal_honours_the_idempotency_key(api_client, casper, basil):
    url = reverse('entry-reversal', kwargs={'pk': transfer(casper.pk, basil.pk, 100).entry_id})

    first = api_client.post(url, headers={'Idempotency-Key': 'undo-1'})
    second = api_client.post(url, headers={'Idempotency-Key': 'undo-1'})

    # Without the key the second call would be a 409.
    assert (first.status_code, second.status_code) == (201, 201)
    assert second.json() == first.json()


# Search


@pytest.fixture
def journal(casper, basil):
    rent = open_account('Rent', type='expense')
    return {
        'rent': ledger.post_entry(
            [debit(rent.pk, 120000 - 30000), credit(casper.pk, 90000)],
            memo='December rent, 12 Harbour Street',
            entry_date=datetime.date(2026, 12, 1),
        ),
        'small': ledger.post_entry(
            [debit(basil.pk, 250), credit(casper.pk, 250)],
            memo='Refund of parking',
            entry_date=datetime.date(2026, 12, 5),
        ),
        'november': ledger.post_entry(
            [debit(rent.pk, 5000), credit(basil.pk, 5000)],
            memo='November RENT top-up',
            entry_date=datetime.date(2026, 11, 28),
        ),
        'rent_account': rent,
    }


def search(client, **filters):
    response = client.get(reverse('entry-list'), filters)
    assert response.status_code == 200, response.data
    return set(ids(response))


def test_search_finds_by_memo_substring_and_by_amount_range(api_client, journal, casper, basil):
    rent, small, november = journal['rent'].pk, journal['small'].pk, journal['november'].pk

    # A substring, in any case, anywhere in the memo.
    assert search(api_client, q='rent') == {rent, november}
    assert search(api_client, q='arbour') == {rent}
    assert search(api_client, q='nothing like this') == set()

    assert search(api_client, amount_min=70000, amount_max=90000) == {rent}
    assert search(api_client, amount_min=5000, amount_max=5000) == {november}
    assert search(api_client, amount_max=250) == {small}
    assert search(api_client, amount_min=90001, amount_max=99999) == set()

    assert search(api_client, date_from='2026-12-01') >= {rent, small}
    assert november not in search(api_client, date_from='2026-12-01')
    assert search(api_client, date_from='2026-11-01', date_to='2026-11-30') == {november}

    assert search(api_client, account=journal['rent_account'].pk) == {rent, november}
    assert search(api_client, q='rent', account=casper.pk, amount_min=90000) == {rent}


def test_the_account_and_the_amount_must_hold_for_the_same_line(api_client, journal, casper, basil):
    fees = open_account('Fees', type='expense')
    split = ledger.post_entry(
        [debit(basil.pk, 900), debit(fees.pk, 100), credit(casper.pk, 1000)],
        memo='Split',
    )

    assert search(api_client, account=fees.pk, amount_min=100, amount_max=100) == {split.pk}
    # The entry has a line on Fees and a line for 900, but they are not the same line.
    assert search(api_client, account=fees.pk, amount_min=900, amount_max=900) == set()


def test_an_entry_with_several_matching_lines_is_returned_once(api_client, journal):
    response = api_client.get(reverse('entry-list'), {'amount_min': 1})

    assert len(ids(response)) == len(set(ids(response)))


@pytest.mark.parametrize(
    'filters',
    [
        {'q': 're'},
        {'amount_min': -1},
        {'amount_min': 'lots'},
        {'amount_min': 200, 'amount_max': 100},
        {'date_from': 'December'},
        {'date_from': '2026-12-02', 'date_to': '2026-12-01'},
        {'account': 'cash'},
    ],
)
def test_search_refuses_malformed_filters(api_client, filters):
    assert api_client.get(reverse('entry-list'), filters).status_code == 400


def test_search_results_page_like_any_list(api_client, casper, basil):
    for number in range(5):
        ledger.post_entry([debit(basil.pk, 10), credit(casper.pk, 10)], memo=f'Recurring fee {number}')

    first = api_client.get(reverse('entry-list'), {'q': 'recurring', 'page_size': 2})
    second = api_client.get(first.data['next'])

    assert len(ids(first)) == len(ids(second)) == 2
    assert not set(ids(first)) & set(ids(second))
    assert all('Recurring' in entry['memo'] for entry in second.data['results'])


def test_search_uses_the_index(journal):
    sql, parameters = search_entries(q='rent').query.sql_with_params()
    with connection.cursor() as cursor:
        # A handful of rows fit on one page, and the planner rightly reads
        # that page instead of an index. Sequential scans are switched off
        # for this transaction to ask a different question: can this query,
        # as the ORM writes it, use the trigram index at all? It could not
        # when the index was on `memo`: icontains compiles to
        # UPPER(memo) LIKE UPPER('%rent%'), so the index is on UPPER(memo).
        cursor.execute('SET LOCAL enable_seqscan = off')
        cursor.execute('EXPLAIN ' + sql, parameters)
        plan = '\n'.join(row[0] for row in cursor.fetchall())

    assert 'Bitmap Index Scan on journal_entry_memo_trgm' in plan, plan


# Bank lines


def test_bank_lines_can_be_listed_and_filtered_by_match(api_client, casper, basil):
    entry = transfer(casper.pk, basil.pk, 500).entry
    matched = BankTransaction.objects.create(
        bank_account=casper,
        external_id='a',
        posted_on=TODAY,
        amount_minor=-500,
        matched_entry=entry,
    )
    unmatched = BankTransaction.objects.create(
        bank_account=casper,
        external_id='b',
        posted_on=TODAY,
        amount_minor=-7,
    )
    BankTransaction.objects.create(bank_account=basil, external_id='a', posted_on=TODAY, amount_minor=500)
    url = reverse('account-bank-transactions', kwargs={'pk': casper.pk})

    assert ids(api_client.get(url)) == [unmatched.pk, matched.pk]
    assert ids(api_client.get(url, {'matched': 'true'})) == [matched.pk]
    assert ids(api_client.get(url, {'matched': 'false'})) == [unmatched.pk]
    assert api_client.get(url).data['results'][1]['matched_entry'] == entry.pk
    missing = api_client.get(reverse('account-bank-transactions', kwargs={'pk': 2**40}))
    assert missing.status_code == 404


# Limits

MAX_MINOR = 2**63 - 1


def test_health_needs_no_credentials(anonymous_client):
    response = anonymous_client.get('/healthz')

    assert (response.status_code, response.json()) == (200, {'status': 'ok'})


@pytest.mark.parametrize('amount_minor', [MAX_MINOR + 1, 10**30])
def test_an_amount_no_bigint_can_hold_is_refused_by_name(api_client, casper, basil, amount_minor):
    response = api_client.post(reverse('transfer-list'), transfer_payload(casper, basil, amount_minor))
    assert (response.status_code, response.data['code']) == (422, 'invalid_amount')

    lines = [{'account': basil.pk, 'debit_minor': amount_minor}, {'account': casper.pk, 'credit_minor': amount_minor}]
    response = api_client.post(reverse('entry-list'), {'memo': 'Too large', 'lines': lines})
    assert (response.status_code, response.data['code']) == (422, 'invalid_entry')

    response = api_client.post(reverse('account-list'), {'name': 'Rich', 'balance_minor': amount_minor})
    assert response.status_code == 400


def test_a_balance_no_bigint_can_hold_is_refused_by_name(api_client):
    first = api_client.post(reverse('account-list'), {'name': 'Rich', 'balance_minor': MAX_MINOR})
    assert first.status_code == 201

    # Each fits; the equity account on the other side would hold both.
    second = api_client.post(reverse('account-list'), {'name': 'Richer', 'balance_minor': 1})

    assert (second.status_code, second.data['code']) == (409, 'balance_limit_exceeded')
    assert not Account.objects.filter(name='Richer').exists()
    assert ledger.accounts_out_of_balance() == []


@pytest.mark.parametrize('account_id', [MAX_MINOR + 1, 10**30, 0, -1])
def test_an_account_id_no_bigint_can_hold_is_not_found(api_client, casper, account_id):
    payload = {'from_account': casper.pk, 'to_account': account_id, 'amount_minor': 1}

    response = api_client.post(reverse('transfer-list'), payload)

    assert (response.status_code, response.data['code']) == (404, 'account_not_found')
    assert api_client.get(f'/api/v1/accounts/{10**30}').status_code == 404
    assert api_client.get(f'/api/v1/entries/{10**30}').status_code == 404


@pytest.mark.django_db(transaction=True)
def test_a_request_that_waits_too_long_for_a_lock_is_503_and_changes_nothing(bookkeeper, casper, basil):
    import threading

    from django.db import transaction

    locked = threading.Event()
    release = threading.Event()

    def hold_casper():
        try:
            with transaction.atomic():
                Account.objects.select_for_update().get(pk=casper.pk)
                locked.set()
                release.wait(10)
        finally:
            connection.close()

    holder = threading.Thread(target=hold_casper, daemon=True)
    holder.start()
    assert locked.wait(10)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '100ms'")
        response = client_for(bookkeeper).post(
            reverse('transfer-list'),
            transfer_payload(casper, basil),
            headers={'Idempotency-Key': 'slow-1'},
        )
    finally:
        release.set()
        holder.join(10)
        with connection.cursor() as cursor:
            cursor.execute('RESET lock_timeout')

    assert (response.status_code, response.data['code']) == (503, 'busy')
    assert response.headers['Retry-After'] == '1'
    assert Account.objects.get(pk=casper.pk).balance_minor == 100000
    # No key was stored, so the retry runs.
    retry = client_for(bookkeeper).post(
        reverse('transfer-list'),
        transfer_payload(casper, basil),
        headers={'Idempotency-Key': 'slow-1'},
    )
    assert retry.status_code == 201


# Who posted it


def test_an_entry_records_who_posted_it(api_client, bookkeeper, casper, basil):
    opened = api_client.post(reverse('account-list'), {'name': 'New', 'balance_minor': 500})
    moved = api_client.post(reverse('transfer-list'), transfer_payload(casper, basil))
    posted = api_client.post(
        reverse('entry-list'),
        {
            'memo': 'By hand',
            'lines': [
                {'account': basil.pk, 'debit_minor': 5},
                {'account': casper.pk, 'credit_minor': 5},
            ],
        },
    )
    approver = make_user('approver', 'reverse_entries')
    undone = client_for(approver).post(reverse('entry-reversal', kwargs={'pk': posted.data['id']}))

    assert posted.data['posted_by'] == bookkeeper.pk
    assert undone.data['posted_by'] == approver.pk
    assert JournalEntry.objects.get(pk=moved.data['entry']).posted_by == bookkeeper
    opening = JournalEntry.objects.get(lines__account_id=opened.data['id'])
    assert opening.posted_by == bookkeeper
    # The fixtures were opened by code, for no user.
    assert JournalEntry.objects.filter(lines__account=casper).order_by('pk').first().posted_by is None


def test_a_user_who_posted_cannot_be_deleted(api_client, bookkeeper, casper, basil):
    from django.db.models import ProtectedError

    api_client.post(reverse('transfer-list'), transfer_payload(casper, basil))

    with pytest.raises(ProtectedError):
        bookkeeper.delete()


# The OpenAPI description


def test_openapi_schema_is_generated(api_client, anonymous_client):
    response = api_client.get(reverse('schema'), {'format': 'json'})

    assert response.status_code == 200
    schema = response.json()
    assert schema['openapi'].startswith('3.')
    assert set(schema['paths']) == {
        '/api/v1/accounts',
        '/api/v1/accounts/{id}',
        '/api/v1/accounts/{id}/bank-transactions',
        '/api/v1/transfers',
        '/api/v1/transfers/{id}',
        '/api/v1/entries',
        '/api/v1/entries/{id}',
        '/api/v1/entries/{id}/reversal',
        '/api/v1/trial-balance',
        '/api/v1/accounts/{id}/close',
        '/api/v1/accounts/{id}/reopen',
        '/api/v1/periods',
        '/api/v1/periods/{id}',
        '/api/v1/periods/{id}/close',
        '/api/v1/periods/{id}/reopen',
        '/api/v1/accounts/{id}/access',
        '/api/v1/drafts',
        '/api/v1/drafts/{id}',
        '/api/v1/drafts/{id}/approve',
        '/api/v1/drafts/{id}/reject',
        '/api/v1/drafts/{id}/withdraw',
    }
    post_entry = schema['paths']['/api/v1/entries']['post']
    assert 'Idempotency-Key' in [parameter['name'] for parameter in post_entry['parameters']]
    assert set(post_entry['responses']) == {'201', '404', '409', '422'}
    search = {parameter['name'] for parameter in schema['paths']['/api/v1/entries']['get']['parameters']}
    assert {'q', 'account', 'amount_min', 'amount_max', 'date_from', 'date_to', 'cursor'} <= search
    # No update or delete of an entry exists to describe.
    assert set(schema['paths']['/api/v1/entries/{id}']) == {'get'}

    assert anonymous_client.get(reverse('schema')).status_code == 401


def test_the_admin_shows_the_journal_and_cannot_change_it(casper, basil, client, django_user_model):
    entry = transfer(casper.pk, basil.pk, 100).entry
    client.force_login(django_user_model.objects.create_superuser('root'))

    assert client.get('/admin/accounts/journalentry/').status_code == 200
    assert client.get(f'/admin/accounts/journalentry/{entry.pk}/change/').status_code == 200
    assert client.post(f'/admin/accounts/journalentry/{entry.pk}/delete/', {'post': 'yes'}).status_code == 403
    assert client.get('/admin/accounts/journalentry/add/').status_code == 403
    assert JournalEntry.objects.filter(pk=entry.pk).exists()
