#!/usr/bin/env bash
# End-to-end check: place two orders for a table, open its bill, pay it.
# Usage: scripts/smoke_test.sh [host]   (default host: localhost)
set -euo pipefail

HOST="${1:-localhost}"
TABS="http://$HOST:8104"
ORDERS="http://$HOST:8101"
TABLE="${TABLE:-$(( (RANDOM % 30) + 1 ))}"

json() { python3 -c "import sys,json; d=json.load(sys.stdin); print(d$1)"; }
new_uuid() { python3 -c "import uuid; print(uuid.uuid4())"; }

echo "1. Waiting for Tabs and the order stub to be ready..."
for _ in $(seq 1 45); do
  if curl -fsS "$TABS/ready" >/dev/null 2>&1 && curl -fsS "$ORDERS/health" >/dev/null 2>&1; then break; fi
  sleep 2
done
curl -fsS "$TABS/ready" >/dev/null || { echo "FAIL: $TABS/ready is not ready"; exit 1; }
curl -fsS "$ORDERS/health" >/dev/null || { echo "FAIL: order stub not reachable at $ORDERS"; exit 1; }

echo "2. Placing two orders for table $TABLE..."
curl -fsS -X POST "$ORDERS/orders" -H 'Content-Type: application/json' \
  -d "{\"table_id\":\"$TABLE\",\"lines\":[{\"item\":\"lager\",\"quantity\":2}]}" >/dev/null
curl -fsS -X POST "$ORDERS/orders" -H 'Content-Type: application/json' \
  -d "{\"table_id\":\"$TABLE\",\"lines\":[{\"item\":\"chips\",\"quantity\":1}]}" >/dev/null

echo "3. Opening the bill..."
TAB_ID=$(curl -fsS -X POST "$TABS/tabs" -H 'Content-Type: application/json' \
  -d "{\"table_id\":\"$TABLE\"}" | json "['id']")
sleep 3   # give the worker time to consume both OrderPlaced events
echo "   tab $TAB_ID total: $(curl -fsS "$TABS/tabs/$TAB_ID" | json "['total']") cents"

echo "4. Settling the bill..."
KEY=$(new_uuid)
RESULT=$(curl -sS -X POST "$TABS/tabs/$TAB_ID/settlements" -H "Idempotency-Key: $KEY")
STATUS=$(echo "$RESULT" | json "['status']")
echo "   payment status: $STATUS"

if [ "$STATUS" = "succeeded" ]; then
  echo "PASS"
else
  echo "FAIL: $RESULT"
  exit 1
fi
