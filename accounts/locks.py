"""
PostgreSQL advisory locks, held until the surrounding transaction ends.

An advisory lock is a lock on a number, not on a row: it can be taken for
something that does not exist yet, such as an idempotency key that has not
been stored. The name is hashed to the 64-bit number PostgreSQL wants. Two
names can hash to the same number; the only effect is that they wait for
each other.
"""

from django.db import connection


def try_advisory_lock(name):
    """Take the lock if it is free and say whether it was. Never waits."""
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))', [name])
        return cursor.fetchone()[0]


def advisory_lock(name):
    """Take the lock, waiting for whoever holds it."""
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', [name])
