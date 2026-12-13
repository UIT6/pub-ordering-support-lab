#!/usr/bin/env bash
# Run from the repository root. Safe to repeat on existing databases.
set -euo pipefail
service="${1:-postgres-pub1}"
case "$service" in
    postgres-pub1) initializer=tabs-db-init-pub1 ;;
    postgres-pub2) initializer=tabs-db-init-pub2 ;;
    postgres-pub3) initializer=tabs-db-init-pub3 ;;
    *) printf 'Unsupported database service: %s\n' "$service" >&2; exit 1 ;;
esac
docker compose run --rm "$initializer"
