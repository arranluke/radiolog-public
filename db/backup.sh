#!/bin/sh
# Database backups, run by the db-backup service in docker-compose.yml.
#
# Takes one backup when the service starts (so you can see straight away
# that it works), then one every day at BACKUP_HOUR (UTC). Each file is
# named after the weekday, so the folder always holds the last 7 days:
#   backups/radiolog-Mon.dump ... backups/radiolog-Sun.dump
#
# Restore (see README, "Backups"):
#   docker exec -i radiolog-db pg_restore -U radiolog -d radiolog --clean --if-exists < backups/radiolog-Mon.dump

HOUR="${BACKUP_HOUR:-3}"

backup() {
    f="/backups/radiolog-$(date +%a).dump"
    # Written to a temporary name first, so a failed or half-finished dump
    # never replaces a good one.
    if pg_dump -Fc -f "$f.tmp" && [ -s "$f.tmp" ]; then
        mv "$f.tmp" "$f"
        echo "[BACKUP] $(date '+%F %T') saved $f ($(du -h "$f" | cut -f1))"
    else
        rm -f "$f.tmp"
        echo "[BACKUP] $(date '+%F %T') FAILED - the previous backups are untouched"
    fi
}

backup
while true; do
    now=$(date +%s)
    next=$(( now - now % 86400 + HOUR * 3600 ))
    [ "$next" -le "$now" ] && next=$(( next + 86400 ))
    echo "[BACKUP] next backup at $(date -u -d "@$next" '+%F %H:%M' 2>/dev/null || echo "$HOUR:00") UTC"
    sleep $(( next - now ))
    backup
done
