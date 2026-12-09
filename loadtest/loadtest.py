"""
A load test with a verdict: many clients in several processes against a
running service, then a check that the books are still right.

Throughput and latency are what a load test usually reports. For a ledger
the first question is another one: under real concurrency, across the
service's worker processes, did any money appear, disappear or move twice?
This script answers that from outside, through the API, and exits non-zero
if the answer is not "no".

    python loadtest/loadtest.py --url http://127.0.0.1:8000 --token <token> --seconds 30

Standard library only. It needs a token whose user may post entries
(accounts.post_entries) and a rate limit raised out of the way (THROTTLE_USER).
"""

import argparse
import http.client
import json
import multiprocessing
import random
import statistics
import sys
import threading
import time
import urllib.parse
import uuid
from collections import Counter

OPENING_BALANCE = 1_000_000


class Client:
    """One keep-alive connection. `proxy_https` says what a TLS-terminating proxy would."""

    def __init__(self, url, token):
        parts = urllib.parse.urlsplit(url)
        self.connection = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=30)
        self.headers = {
            'Authorization': f'Token {token}',
            'Content-Type': 'application/json',
            'X-Forwarded-Proto': 'https',
        }

    def request(self, method, path, body=None, **headers):
        payload = json.dumps(body) if body is not None else None
        started = time.perf_counter()
        try:
            self.connection.request(method, path, body=payload, headers={**self.headers, **headers})
            response = self.connection.getresponse()
            raw = response.read()
        except (OSError, http.client.HTTPException):
            self.connection.close()
            return 0, None, time.perf_counter() - started
        elapsed = time.perf_counter() - started
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = None
        return response.status, data, elapsed


def worker(url, token, accounts, seconds, seed, results):
    random.seed(seed)
    client = Client(url, token)
    outcomes = Counter()
    timings = []
    transfers_made = 0
    replays_agreed = replays_disagreed = 0
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        roll = random.random()
        if roll < 0.70:
            # A transfer between two random accounts. Many pairs collide, and
            # for any pair the opposite direction is as likely: the deadlock case.
            source, destination = random.sample(accounts, 2)
            body = {'from_account': source, 'to_account': destination, 'amount_minor': random.randint(1, 5000)}
            if random.random() < 0.25:
                # Sent three times with one key, as a client that timed out would.
                key = uuid.uuid4().hex
                answers = [
                    client.request('POST', '/api/v1/transfers', body, **{'Idempotency-Key': key}) for _ in range(3)
                ]
                for status, _, elapsed in answers:
                    outcomes[f'transfer(keyed) {status}'] += 1
                    timings.append(elapsed)
                created = [data['id'] for status, data, _ in answers if status == 201]
                transfers_made += 1 if created else 0
                if len(set(created)) > 1:
                    replays_disagreed += 1
                elif created:
                    replays_agreed += 1
            else:
                status, _, elapsed = client.request('POST', '/api/v1/transfers', body)
                outcomes[f'transfer {status}'] += 1
                timings.append(elapsed)
                transfers_made += status == 201
        elif roll < 0.85:
            status, _, elapsed = client.request('GET', f'/api/v1/accounts/{random.choice(accounts)}')
            outcomes[f'read account {status}'] += 1
            timings.append(elapsed)
        elif roll < 0.95:
            status, _, elapsed = client.request('GET', '/api/v1/entries?q=transfer&page_size=20')
            outcomes[f'search {status}'] += 1
            timings.append(elapsed)
        else:
            status, _, elapsed = client.request('GET', '/api/v1/trial-balance')
            outcomes[f'trial balance {status}'] += 1
            timings.append(elapsed)
    results.put((outcomes, timings, transfers_made, replays_agreed, replays_disagreed))


def run_threads(url, token, accounts, seconds, threads, seed, results):
    started = [
        threading.Thread(target=worker, args=(url, token, accounts, seconds, seed * 1000 + number, results))
        for number in range(threads)
    ]
    for thread in started:
        thread.start()
    for thread in started:
        thread.join()


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--url', default='http://127.0.0.1:8000')
    parser.add_argument('--token', required=True)
    parser.add_argument('--seconds', type=int, default=30)
    parser.add_argument('--processes', type=int, default=4)
    parser.add_argument('--threads', type=int, default=8, help='per process')
    parser.add_argument('--accounts', type=int, default=20)
    options = parser.parse_args()

    setup = Client(options.url, options.token)
    run = uuid.uuid4().hex[:8]
    accounts = []
    for number in range(options.accounts):
        status, data, _ = setup.request(
            'POST', '/api/v1/accounts', {'name': f'load-{run}-{number}', 'balance_minor': OPENING_BALANCE}
        )
        if status != 201:
            sys.exit(f'could not open an account: {status} {data}')
        accounts.append(data['id'])
    print(
        f'{options.accounts} accounts of {OPENING_BALANCE} each; {options.processes} processes x '
        f'{options.threads} threads for {options.seconds} s against {options.url}'
    )

    results = multiprocessing.Queue()
    processes = [
        multiprocessing.Process(
            target=run_threads,
            args=(options.url, options.token, accounts, options.seconds, options.threads, number, results),
        )
        for number in range(options.processes)
    ]
    started = time.monotonic()
    for process in processes:
        process.start()
    collected = [results.get() for _ in range(options.processes * options.threads)]
    for process in processes:
        process.join()
    elapsed = time.monotonic() - started

    outcomes, timings = Counter(), []
    transfers_made = agreed = disagreed = 0
    for one, times, made, same, different in collected:
        outcomes += one
        timings += times
        transfers_made += made
        agreed += same
        disagreed += different

    print(f'\n{len(timings)} requests in {elapsed:.1f} s: {len(timings) / elapsed:.0f} a second')
    print(
        f'latency: median {statistics.median(timings) * 1000:.0f} ms, '
        f'p95 {percentile(timings, 0.95) * 1000:.0f} ms, p99 {percentile(timings, 0.99) * 1000:.0f} ms, '
        f'max {max(timings) * 1000:.0f} ms'
    )
    for name, count in sorted(outcomes.items()):
        print(f'  {name:28s} {count}')

    # The verdict.
    problems = []
    total = 0
    for account in accounts:
        status, data, _ = setup.request('GET', f'/api/v1/accounts/{account}')
        if status != 200:
            problems.append(f'account {account} could not be read: {status}')
            continue
        total += data['balance_minor']
        if data['balance_minor'] < 0:
            problems.append(f'account {account} is below zero: {data["balance_minor"]}')
    expected = OPENING_BALANCE * options.accounts
    if total != expected:
        problems.append(f'money was not conserved: the accounts hold {total}, they were opened with {expected}')
    status, report, _ = setup.request('GET', '/api/v1/trial-balance')
    if status != 200 or not report['balanced']:
        problems.append('the trial balance does not balance')
    if disagreed:
        problems.append(f'{disagreed} keyed requests produced more than one transfer')
    unexpected = {
        name: count for name, count in outcomes.items() if name.rsplit(' ', 1)[1] not in ('200', '201', '409', '503')
    }
    if unexpected:
        problems.append(f'unexpected answers: {unexpected}')

    print(f'\ntransfers made: {transfers_made}; keyed requests sent three times that made one transfer: {agreed}')
    print(f'the accounts hold {total} of {expected}; trial balance balanced: {bool(report and report["balanced"])}')
    if problems:
        print('\nFAILED')
        for problem in problems:
            print(' -', problem)
        sys.exit(1)
    print('\nOK: no money appeared, disappeared or moved twice.')


if __name__ == '__main__':
    main()
