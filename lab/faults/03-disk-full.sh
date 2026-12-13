#!/usr/bin/env bash
# Incident 3: the root disk fills up and PostgreSQL stops accepting writes.
#
# Hypothesis: once the disk is full, settling a bill fails with 503 (the database
# cannot write), /ready reports the database check, and the CloudWatch disk alarm
# fires above 85%. Deleting the filler file restores service without data loss,
# because PostgreSQL refuses writes rather than writing half a transaction.
#
# Only for the throwaway lab instance: it deliberately fills the disk.
# Usage: LAB_ALLOW_DISK_FILL=1 lab/faults/03-disk-full.sh inject | recover
. "$(dirname "$0")/../../scripts/lib.sh"
FILLER=/var/tmp/lab-disk-filler.img

case "${1:-}" in
  inject)
    [ "$(uname -s)" = "Linux" ] && [ "${LAB_ALLOW_DISK_FILL:-}" = "1" ] || {
      echo "Refusing: run only on the lab EC2 instance with LAB_ALLOW_DISK_FILL=1"; exit 2; }
    free_kb=$(df --output=avail / | tail -1)
    fill_kb=$(( free_kb - 20 * 1024 ))          # leave about 20 MB
    say "filling / with $(( fill_kb / 1024 )) MB at $FILLER"
    sudo fallocate -l "${fill_kb}K" "$FILLER"
    df -h /
    say "fault injected. Try scripts/smoke_test.sh, then investigate with scripts/diagnose.sh"
    ;;
  recover)
    say "largest items under /var (to show how the culprit is found):"
    sudo du -xh /var 2>/dev/null | sort -rh | head -5 || true   # head closes the pipe early; do not let pipefail stop the recovery
    sudo rm -f "$FILLER"
    df -h /
    say "disk freed; checking readiness"
    sleep 5; curl -s "http://$HOST:8104/ready"; echo
    ;;
  *) echo "usage: $0 inject | recover"; exit 2 ;;
esac
