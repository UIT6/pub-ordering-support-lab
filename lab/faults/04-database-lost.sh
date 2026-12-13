#!/usr/bin/env bash
# Incident 4: the tabs database is dropped by mistake and restored from backup.
#
# Hypothesis: after the drop, every bill and payment call fails (503) and /ready
# reports the database. Restoring the newest backup brings back everything up to the
# backup time (the RPO equals the time since that backup). Orders placed after the
# backup are not lost for good: at checkout Tabs re-reads the table's orders from
# Ordering (here the order stub) and fills in missing entries.
#
# Usage: lab/faults/04-database-lost.sh inject | recover
. "$(dirname "$0")/../../scripts/lib.sh"
TABLE=21

case "${1:-}" in
  inject)
    say "taking a backup first (in real life this is the scheduled hourly backup)"
    scripts/backup_db.sh
    say "placing an order for table $TABLE AFTER the backup"
    curl -fsS -X POST "http://$HOST:8101/orders" -H 'Content-Type: application/json' \
      -d "{\"table_id\":\"$TABLE\",\"lines\":[{\"item\":\"stout\",\"quantity\":2}]}" > /dev/null
    sleep 3
    say "simulating the mistake: DROP DATABASE tabs"
    pg psql -X -U "$PGADMIN" -d postgres -c "DROP DATABASE tabs WITH (FORCE)"
    say "fault injected. Investigate with scripts/diagnose.sh"
    ;;
  recover)
    latest=$(ls -1t backups/tabs-*.dump | head -1)
    scripts/restore_db.sh "$latest"
    sleep 3
    say "settling table $TABLE: the post-backup order should be recovered from the order stub"
    tab=$(curl -s -X POST "http://$HOST:8104/tabs" -H 'Content-Type: application/json' -d "{\"table_id\":\"$TABLE\"}" \
      | python3 -c "import sys,json; print(json.load(sys.stdin)['id'])")
    curl -s -X POST "http://$HOST:8104/tabs/$tab/settlements" \
      -H "Idempotency-Key: $(python3 -c 'import uuid;print(uuid.uuid4())')" \
      | python3 -c "import sys,json; p=json.load(sys.stdin); print(f\"  payment {p['status']}, amount {p.get('amount')} cents (expect 1300)\")"
    ;;
  *) echo "usage: $0 inject | recover"; exit 2 ;;
esac
