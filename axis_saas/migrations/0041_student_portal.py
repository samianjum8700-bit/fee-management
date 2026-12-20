import secrets
import string

from django.contrib.auth.hashers import make_password
from django.db import migrations, models


def backfill_student_credentials(apps, schema_editor):
    from django_tenants.utils import schema_context

    SchoolClient = apps.get_model('axis_saas', 'SchoolClient')
    Student = apps.get_model('axis_saas', 'Student')
    StudentCredential = apps.get_model('axis_saas', 'StudentCredential')

    with schema_context('public'):
        tenants = list(SchoolClient.objects.all().iterator())

    for tenant in tenants:
        with schema_context(tenant.schema_name):
            # Use only columns that existed before this migration.  The
            # historical Student model includes biometric_login_enabled,
            # but django-tenants can execute this public RunPython before
            # tenant schemas receive the AddField operation. Selecting
            # values_list avoids that forward-reference column failure.
            student_rows = list(Student.objects.values_list(
                'pk',
                'name',
            ).iterator())

        with schema_context('public'):
            for student_id, name in student_rows:
                credential = StudentCredential.objects.filter(
                    student_id=student_id,
                    schema_name=tenant.schema_name,
                ).first()
                if credential:
                    continue
                base = (name or 'student').strip().lower().replace(' ', '.')
                base = ''.join(char if char.isalnum() or char in '_.-' else '.' for char in base).strip('.') or 'student'
                while True:
                    suffix = ''.join(secrets.choice(string.digits) for _ in range(4))
                    username = f'{base}.{suffix}'
                    if not StudentCredential.objects.filter(username=username).exists():
                        break
                alphabet = string.ascii_letters + string.digits + '!@#$%^&*'
                while True:
                    raw_password = ''.join(secrets.choice(alphabet) for _ in range(14))
                    if (
                        any(char.isupper() for char in raw_password)
                        and any(char.islower() for char in raw_password)
                        and any(char.isdigit() for char in raw_password)
                        and any(char in '!@#$%^&*' for char in raw_password)
                    ):
                        break
                StudentCredential.objects.create(
                    username=username,
                    password=make_password(raw_password),
                    visible_password=raw_password,
                    student_id=student_id,
                    schema_name=tenant.schema_name,
                    is_active=True,
                )


class Migration(migrations.Migration):

    dependencies = [
        ('axis_saas', '0040_timetable_load_target_limits'),
    ]

    operations = [
        migrations.AddField(
            model_name='student',
            name='biometric_login_enabled',
            field=models.BooleanField(
                default=True,
                help_text='Allow this student to register and use biometric login.',
            ),
        ),
        migrations.CreateModel(
            name='StudentCredential',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('username', models.CharField(max_length=150, unique=True)),
                ('password', models.CharField(max_length=128)),
                ('visible_password', models.CharField(blank=True, max_length=128, null=True)),
                ('student_id', models.PositiveIntegerField()),
                ('schema_name', models.CharField(max_length=63)),
                ('is_active', models.BooleanField(default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('last_login', models.DateTimeField(blank=True, null=True)),
                ('failed_attempts', models.PositiveIntegerField(default=0)),
                ('locked_until', models.DateTimeField(blank=True, null=True)),
            ],
            options={'ordering': ['username']},
        ),
        migrations.AddConstraint(
            model_name='studentcredential',
            constraint=models.UniqueConstraint(
                fields=('student_id', 'schema_name'),
                name='axis_unique_student_portal_credential',
            ),
        ),
        migrations.CreateModel(
            name='StudentBiometricCredential',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('student_id', models.PositiveIntegerField(db_index=True)),
                ('schema_name', models.CharField(db_index=True, max_length=63)),
                ('credential_id', models.TextField(unique=True)),
                ('public_key', models.TextField(blank=True, default='')),
                ('sign_count', models.PositiveIntegerField(default=0)),
                ('enabled', models.BooleanField(default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'ordering': ['-created_at'],
                'unique_together': {('student_id', 'schema_name', 'credential_id')},
            },
        ),
        migrations.RunPython(
            backfill_student_credentials,
            migrations.RunPython.noop,
        ),
    ]
