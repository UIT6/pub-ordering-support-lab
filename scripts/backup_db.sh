#!/usr/bin/env bash
# Back up the tabs database to backups/tabs-<UTC time>.dump (pg_dump custom format,
# including the CREATE DATABASE statement and its grants).
# Optional: BACKUP_S3_URI=s3://bucket/prefix uploads a copy. KEEP=N keeps the newest N (default 14).
# Schedule (cron, hourly):  0 * * * * cd /opt/lab && scripts/backup_db.sh >> backups/backup.log 2>&1
. "$(dirname "$0")/lib.sh"

mkdir -p backups
file="backups/tabs-$(date -u +%Y%m%dT%H%M%SZ).dump"
pg pg_dump -U "$PGADMIN" --create -Fc tabs > "$file.part"
mv "$file.part" "$file"          # never leave a half-written file that looks complete
size=$(wc -c < "$file")
[ "$size" -gt 1024 ] || { say "FAIL: backup $file is only $size bytes"; exit 1; }
say "backup written: $file ($size bytes)"

if [ -n "${BACKUP_S3_URI:-}" ]; then
  aws s3 cp --only-show-errors "$file" "$BACKUP_S3_URI/$(basename "$file")"
  say "uploaded to $BACKUP_S3_URI"
fi

ls -1t backups/tabs-*.dump | tail -n +"$(( ${KEEP:-14} + 1 ))" | xargs -r rm --
