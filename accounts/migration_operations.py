"""
Migration operations for tables that are large and in use.

Django's AddConstraint for a CHECK runs ALTER TABLE ... ADD CONSTRAINT,
which scans the whole table under a lock that blocks reads and writes. The
operation here does the same in two statements: add the constraint NOT VALID
(a moment under that lock, no scan; new and changed rows are checked from
then on), then VALIDATE it (the scan, under a lock that blocks neither reads
nor writes).

The migration that uses it must set `atomic = False`. In one transaction
the first statement's lock would be held until the second finished, and
nothing would be gained.
"""

from django.db import migrations


class AddConstraintNotValid(migrations.AddConstraint):
    """AddConstraint for a CHECK on an existing table, without blocking it for the scan."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.in_atomic_block:
            raise RuntimeError('AddConstraintNotValid needs a migration with atomic = False.')
        model = to_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return
        table = schema_editor.quote_name(model._meta.db_table)
        name = schema_editor.quote_name(self.constraint.name)
        definition = self.constraint.constraint_sql(model, schema_editor)
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(
                'SELECT 1 FROM pg_constraint WHERE conname = %s AND conrelid = %s::regclass',
                [self.constraint.name, model._meta.db_table],
            )
            exists = cursor.fetchone() is not None
        # If an earlier run added it and failed while validating, the fix is
        # to correct the rows and run the migration again: it resumes here.
        if not exists:
            schema_editor.execute(f'ALTER TABLE {table} ADD {definition} NOT VALID')
        schema_editor.execute(f'ALTER TABLE {table} VALIDATE CONSTRAINT {name}')

    def describe(self):
        return f'Create constraint {self.constraint.name} on model {self.model_name}, without blocking the table'
