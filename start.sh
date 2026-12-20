#!/bin/bash
set -e

# Wait for database to be ready (max 30s)
echo "Waiting for PostgreSQL..."
for i in {1..30}; do
    if python -c "import os, psycopg2; psycopg2.connect(os.environ['DATABASE_URL'])" 2>/dev/null; then
        echo "Database ready!"
        break
    fi
    echo "Waiting... ($i/30)"
    sleep 1
done

# Run migrations (public + tenants)
echo "Running migrations..."
python manage.py migrate
python manage.py migrate_schemas --shared

# Bootstrap a tenant only when explicitly enabled with deployment secrets.
if [ "${BOOTSTRAP_DEFAULT_TENANT:-false}" = "true" ]; then
    : "${DEFAULT_TENANT_SCHEMA:?Set DEFAULT_TENANT_SCHEMA to bootstrap a tenant}"
    : "${DEFAULT_TENANT_ADMIN_USERNAME:?Set DEFAULT_TENANT_ADMIN_USERNAME to bootstrap a tenant}"
    : "${DEFAULT_TENANT_ADMIN_PASSWORD:?Set DEFAULT_TENANT_ADMIN_PASSWORD to bootstrap a tenant}"

    echo "Bootstrapping the configured tenant if missing..."
    python manage.py shell -c '
import os
from axis_saas.models import SchoolClient

SchoolClient.objects.get_or_create(
    schema_name=os.environ["DEFAULT_TENANT_SCHEMA"],
    defaults={
        "name": os.environ.get("DEFAULT_TENANT_NAME", "School"),
        "admin_username": os.environ["DEFAULT_TENANT_ADMIN_USERNAME"],
        "admin_password": os.environ["DEFAULT_TENANT_ADMIN_PASSWORD"],
        "is_active": True,
    },
)
'
else
    echo "Skipping tenant bootstrap; no default credentials are created."
fi

# Start Gunicorn
echo "Starting Gunicorn..."
exec gunicorn axis_saas.wsgi:application --bind 0.0.0.0:7860 --workers 2 --threads 4 --worker-class gthread
