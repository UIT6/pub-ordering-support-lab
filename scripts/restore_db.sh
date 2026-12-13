#!/usr/bin/env bash
# Restore the tabs database from a backup made by backup_db.sh.
# Usage: scripts/restore_db.sh backups/tabs-YYYYMMDDTHHMMSSZ.dump
# Stops the Tabs API and worker, replaces the database, starts them again.
. "$(dirname "$0")/lib.sh"

file="${1:?usage: scripts/restore_db.sh <backup file>}"
[ -s "$file" ] || { say "FAIL: $file is missing or empty"; exit 1; }

say "checking the backup can be read"
pg pg_restore --list < "$file" > /dev/null

if [ -z "${LOCAL_PG:-}" ]; then
  say "stopping tabs and tabs-worker so nothing writes during the restore"
  docker compose stop tabs tabs-worker
  # Recreates the roles if the whole volume was lost (safe to run when they exist).
  docker compose run --rm tabs-db-init > /dev/null
fi

say "replacing the tabs database"
pg psql -X -v ON_ERROR_STOP=1 -U "$PGADMIN" -d postgres -c "DROP DATABASE IF EXISTS tabs WITH (FORCE)"
pg pg_restore -U "$PGADMIN" --create --exit-on-error -d postgres < "$file"

if [ -z "${LOCAL_PG:-}" ]; then
  docker compose start tabs tabs-worker
fi
say "restored from $file"
pg psql -X -U "$PGADMIN" -d tabs -At -c \
  "SELECT 'tabs: ' || (SELECT count(*) FROM tabs) || ', payments: ' || (SELECT count(*) FROM payments) || ', latest payment: ' || coalesce((SELECT max(created_at)::text FROM payments), 'none')"
