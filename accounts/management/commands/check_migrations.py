from django.contrib.postgres.operations import AddIndexConcurrently
from django.core.management.base import BaseCommand, CommandError
from django.db import migrations, models
from django.db.migrations.loader import MigrationLoader

from accounts.migration_operations import AddConstraintNotValid

# Migrations written before this check existed. They are applied wherever
# this code runs and are not rewritten: changing an applied migration is its
# own kind of risk. docs/MODERNIZATION.md, section 9, lists what each would
# have to be on a large table.
BASELINE = 27


def number(name):
    return int(name.split('_', 1)[0])


def problems_in(migration):
    """What in a migration would block a table that is large and in use."""
    created = {
        operation.name.lower() for operation in migration.operations if isinstance(operation, migrations.CreateModel)
    }
    found = []
    safe = False
    for operation in migration.operations:
        model = getattr(operation, 'model_name', None)
        on_existing_table = model is not None and model.lower() not in created
        if isinstance(operation, AddConstraintNotValid | AddIndexConcurrently):
            safe = True
        elif isinstance(operation, migrations.AddIndex) and on_existing_table:
            found.append(
                f'AddIndex {operation.index.name} on {model}: CREATE INDEX blocks writes for the whole build. '
                'Use AddIndexConcurrently.'
            )
        elif isinstance(operation, migrations.AddConstraint) and on_existing_table:
            if isinstance(operation.constraint, models.CheckConstraint):
                found.append(
                    f'AddConstraint {operation.constraint.name} on {model}: the check scans the table under a lock '
                    'that blocks reads and writes. Use accounts.migration_operations.AddConstraintNotValid.'
                )
            else:
                found.append(
                    f'AddConstraint {operation.constraint.name} on {model}: building its index blocks writes. '
                    'Build the index concurrently first, then attach the constraint to it.'
                )
    if safe and migration.atomic:
        found.append('It uses a non-blocking operation and is atomic: set atomic = False, or the lock is held anyway.')
    return found


class Command(BaseCommand):
    help = 'Fail when a migration adds an index or a constraint to an existing table in a way that blocks it.'

    def handle(self, *args, **options):
        loader = MigrationLoader(None)
        failures = []
        for (app, name), migration in sorted(loader.disk_migrations.items()):
            if app != 'accounts' or number(name) <= BASELINE:
                continue
            failures += [f'{name}: {problem}' for problem in problems_in(migration)]
        if failures:
            raise CommandError('\n'.join(failures))
        self.stdout.write('No migration after the baseline blocks an existing table.')
