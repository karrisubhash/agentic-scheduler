#!/bin/sh
# Runs once, when the database volume is created. Adds the login that the free-form SQL tool uses.
# The migration grants it SELECT on three tables; it can read nothing else and write nothing.
set -e
psql -v ON_ERROR_STOP=1 -v password="$READONLY_PASSWORD" --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
CREATE ROLE scheduler_readonly LOGIN PASSWORD :'password' CONNECTION LIMIT 10;
ALTER ROLE scheduler_readonly SET default_transaction_read_only = on;
SQL
