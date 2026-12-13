#!/bin/sh
set -eu
: "${TABS_DB_PASSWORD:?TABS_DB_PASSWORD must be set}"

# Serialize database creation across concurrent runs. The owner remains NOLOGIN.
# Read the application password from the environment, escaping it as an SQL literal.
psql -X -v ON_ERROR_STOP=1 -d postgres <<'SQL'
SELECT pg_advisory_lock(41720, 104);
SELECT 'CREATE ROLE tabs_owner NOLOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'tabs_owner')
\gexec
SELECT 'CREATE ROLE tabs_app NOLOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'tabs_app')
\gexec
SELECT 'CREATE DATABASE tabs OWNER tabs_owner'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'tabs')
\gexec
REVOKE ALL ON DATABASE tabs FROM PUBLIC;
GRANT CONNECT ON DATABASE tabs TO tabs_app;
\getenv app_password TABS_DB_PASSWORD
SELECT format('ALTER ROLE tabs_app LOGIN PASSWORD %L', :'app_password')
\gexec
SQL

# Apply every version atomically; serialize migration runners across containers.
for migration in /bootstrap/migrations/[0-9]*.sql; do
    version=$(basename "$migration" .sql)
    {
        cat <<'SQL'
SELECT pg_advisory_xact_lock(41720, 104);
SET ROLE tabs_owner;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);
SQL
        # The first tutorial initializer recorded '0001'; preserve those databases.
        if [ "$version" = "0001_create_tabs" ]; then
            version=0001
        fi
        printf "SELECT NOT EXISTS (SELECT FROM schema_migrations WHERE version = '%s') AS apply_migration\n" "$version"
        printf '\\gset\n\\if :apply_migration\n'
        cat "$migration"
        printf "INSERT INTO schema_migrations (version) VALUES ('%s');\n" "$version"
        cat <<'SQL'
\endif
GRANT USAGE ON SCHEMA public TO tabs_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO tabs_app;
REVOKE ALL ON schema_migrations FROM tabs_app;
SQL
    } | psql -X --single-transaction -v ON_ERROR_STOP=1 -U "$PGUSER" -d tabs
done
printf "Tabs database ready\n"
