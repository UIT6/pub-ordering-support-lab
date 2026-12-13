#!/usr/bin/env bash
# Incident 2: the Tabs worker stops, so new orders stop reaching customers' bills.
#
# Hypothesis: with tabs-worker stopped, the API stays up (/health 200) but /ready turns
# 503 because worker heartbeats go stale. OrderPlaced events wait in the
# tabs.ordering-events queue instead of being lost. When the worker starts again it
# drains the backlog and every order appears on the bill exactly once.
#
# Usage: lab/faults/02-worker-stopped.sh inject | recover
. "$(dirname "$0")/../../scripts/lib.sh"
TABLE=12

case "${1:-}" in
  inject)
    say "stopping tabs-worker"
    docker compose stop tabs-worker
    say "placing 3 orders for table $TABLE while the worker is down"
    for item in lager stout chips; do
      curl -fsS -X POST "http://$HOST:8101/orders" -H 'Content-Type: application/json' \
        -d "{\"table_id\":\"$TABLE\",\"lines\":[{\"item\":\"$item\",\"quantity\":1}]}" > /dev/null
    done
    say "fault injected. Now investigate as if a customer reported a missing order:"
    say "  scripts/diagnose.sh ; curl -s http://$HOST:8104/tables/$TABLE/tab"
    ;;
  recover)
    say "starting tabs-worker"
    docker compose start tabs-worker
    for _ in $(seq 1 30); do
      curl -fsS "http://$HOST:8104/ready" > /dev/null 2>&1 && break; sleep 2
    done
    say "ready: $(curl -s "http://$HOST:8104/ready")"
    say "bill for table $TABLE (expect 3 orders, total 2700 cents on top of anything earlier):"
    curl -s -X POST "http://$HOST:8104/tabs" -H 'Content-Type: application/json' -d "{\"table_id\":\"$TABLE\"}" \
      | python3 -c "import sys,json; t=json.load(sys.stdin); print(f\"  orders: {len(t['orders'])}, total: {t['total']}\")"
    ;;
  *) echo "usage: $0 inject | recover"; exit 2 ;;
esac
