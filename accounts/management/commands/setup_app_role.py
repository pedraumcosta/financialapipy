from django.core.management.base import BaseCommand, CommandError
from django.db import connection

# Tables whose rows are never changed once written. The application role is
# not given UPDATE or DELETE on them at all: the append-only triggers refuse
# those, and without the privilege the statement does not get that far.
APPEND_ONLY = ('journal_entry', 'journal_line', 'accounting_period_event', 'bank_transaction_revision')


class Command(BaseCommand):
    help = (
        'Give a database role what the application needs at run time and no more. '
        'Run it as the owner of the tables, after every migrate.'
    )

    def add_arguments(self, parser):
        parser.add_argument('role', help='The role the web and worker processes connect as.')
        parser.add_argument(
            '--create-with-password-from',
            metavar='ENV_VAR',
            help='Create the role, able to log in, with the password in this environment variable.',
        )

    def handle(self, role, create_with_password_from=None, **options):
        import os

        quoted = connection.ops.quote_name(role)
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1 FROM pg_roles WHERE rolname = %s', [role])
            exists = cursor.fetchone() is not None
            if not exists:
                if not create_with_password_from:
                    raise CommandError(f'Role {role} does not exist. Create it, or pass --create-with-password-from.')
                password = os.environ.get(create_with_password_from)
                if not password:
                    raise CommandError(f'{create_with_password_from} is not set.')
                # No superuser, no CREATEDB, no CREATEROLE: those are the defaults.
                cursor.execute(f'CREATE ROLE {quoted} LOGIN PASSWORD %s', [password])

            cursor.execute('SELECT current_database(), current_schema()')
            database, schema = cursor.fetchone()
            cursor.execute(f'GRANT CONNECT ON DATABASE {connection.ops.quote_name(database)} TO {quoted}')
            cursor.execute(f'GRANT USAGE ON SCHEMA {schema} TO {quoted}')
            # Start from nothing, so that running this again after a change
            # here takes away what is no longer listed.
            cursor.execute(f'REVOKE ALL ON ALL TABLES IN SCHEMA {schema} FROM {quoted}')
            # Rows, yes. Not TRUNCATE (it bypasses row triggers), not
            # REFERENCES or TRIGGER (those are for changing the schema).
            cursor.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema} TO {quoted}')
            for table in APPEND_ONLY:
                cursor.execute(f'REVOKE UPDATE, DELETE ON {connection.ops.quote_name(table)} FROM {quoted}')
            cursor.execute(f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {schema} TO {quoted}')
        self.stdout.write(
            f'{role} may read and write rows, and only read and insert on: {", ".join(APPEND_ONLY)}. '
            'It owns nothing, so it cannot change tables, drop triggers or truncate.'
        )
