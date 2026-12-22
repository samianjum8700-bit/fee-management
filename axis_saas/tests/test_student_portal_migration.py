import importlib
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.hashers import check_password
from django.test import SimpleTestCase

student_portal_migration = importlib.import_module(
    'axis_saas.migrations.0041_student_portal'
)


class FakeQuerySet(list):
    def iterator(self):
        return iter(self)

    def first(self):
        return self[0] if self else None

    def exists(self):
        return bool(self)


class StudentCredentialBackfillTests(SimpleTestCase):
    def test_backfill_reads_legacy_columns_and_is_idempotent(self):
        tenant = SimpleNamespace(schema_name='school_one')
        credential_rows = [
            SimpleNamespace(student_id=2, schema_name='school_one', username='existing'),
        ]

        class SchoolClientManager:
            def all(self):
                return FakeQuerySet([tenant])

        class StudentManager:
            def values_list(self, *fields):
                if fields != ('pk', 'name'):
                    raise AssertionError('Backfill selected a column unavailable before migration.')
                return FakeQuerySet([(1, 'Ayesha Khan'), (2, 'Existing Student')])

        class StudentCredentialManager:
            def filter(self, **filters):
                return FakeQuerySet([
                    row for row in credential_rows
                    if all(getattr(row, key) == value for key, value in filters.items())
                ])

            def create(self, **values):
                row = SimpleNamespace(**values)
                credential_rows.append(row)
                return row

        models = {
            'SchoolClient': SimpleNamespace(objects=SchoolClientManager()),
            'Student': SimpleNamespace(objects=StudentManager()),
            'StudentCredential': SimpleNamespace(objects=StudentCredentialManager()),
        }
        apps = SimpleNamespace(get_model=lambda _app, model: models[model])

        with patch(
            'django_tenants.utils.schema_context',
            side_effect=lambda _schema: nullcontext(),
        ):
            student_portal_migration.backfill_student_credentials(apps, None)
            student_portal_migration.backfill_student_credentials(apps, None)

        created = next(row for row in credential_rows if row.student_id == 1)
        self.assertEqual(len(credential_rows), 2)
        self.assertEqual(created.schema_name, tenant.schema_name)
        self.assertTrue(check_password(created.visible_password, created.password))
        self.assertEqual(len(created.visible_password), 14)
        self.assertTrue(any(char.isupper() for char in created.visible_password))
        self.assertTrue(any(char.islower() for char in created.visible_password))
        self.assertTrue(any(char.isdigit() for char in created.visible_password))
        self.assertTrue(any(char in '!@#$%^&*' for char in created.visible_password))
