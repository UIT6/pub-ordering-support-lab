#!/usr/bin/env bash
# First-response checks for the Tabs stack. Read-only: changes nothing.
# Usage: scripts/diagnose.sh            (run on the host that runs Docker)
. "$(dirname "$0")/lib.sh"
set +e

section() { printf '\n== %s ==\n' "$1"; }

section "Host"
uptime
df -h / | tail -1 | awk '{print "disk /: " $5 " used, " $4 " free"}'
if command -v free >/dev/null; then free -m | awk 'NR==2{print "memory: " $3 " MB used of " $2 " MB"}'; fi

section "Containers"
docker compose ps --format 'table {{.Service}}\t{{.State}}\t{{.Status}}'

section "Endpoints"
for url in "http://$HOST:8104/health" "http://$HOST:8104/ready" "http://$HOST:8101/health"; do
  code=$(curl -s -o /tmp/diag_body -w '%{http_code}' --max-time 3 "$url")
  printf '%-34s %s %s\n' "$url" "${code:-000}" "$(head -c 160 /tmp/diag_body 2>/dev/null)"
done

section "RabbitMQ queues (messages waiting / consumers)"
curl -s --max-time 3 -u "$RMQ_USER:$RMQ_PASS" "http://$HOST:15672/api/queues" \
  | python3 -c "import sys,json
try:
    for q in json.load(sys.stdin): print(f\"{q['name']:<34} {q.get('messages',0):>6} msgs  {q.get('consumers',0)} consumers\")
except Exception as e: print('management API unavailable:', e)"

section "Database"
pg psql -X -U "$PGADMIN" -d tabs -At -c "SELECT 'connections: ' || count(*) FROM pg_stat_activity" 2>&1 | head -2
pg psql -X -U "$PGADMIN" -d tabs -At -c "SELECT status || ': ' || count(*) FROM payments GROUP BY status" 2>&1 | head -6

section "Recent errors (last 10 min)"
docker compose logs --since 10m --no-color 2>/dev/null | grep -Ei '"level": ?"(ERROR|CRITICAL)"|error|panic|fatal' | tail -15 || true
