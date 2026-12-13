# Shared helpers for the lab scripts. Source it: . "$(dirname "$0")/lib.sh"
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
[ -f .env ] && set -a && . ./.env && set +a
PGADMIN="${POSTGRES_USER:-pub}"
RMQ_USER="${RABBITMQ_USER:-pub}"
RMQ_PASS="${RABBITMQ_PASS:-pub-local-dev}"
HOST="${HOST:-localhost}"

# Run a PostgreSQL client command inside the postgres container.
# LOCAL_PG=1 runs it on this machine instead (used when testing without Docker).
pg() {
  if [ -n "${LOCAL_PG:-}" ]; then "$@"; else docker compose exec -T postgres "$@"; fi
}

ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }
say() { printf '[%s] %s\n' "$(ts)" "$*"; }
