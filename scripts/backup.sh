#!/usr/bin/env bash
# Nightly backup ON the Pi: data and secrets into ~/backups/day-trader-YYYY-MM-DD.tgz, keeping KEEP days.
# This protects against mistakes, not a dead SD card: copy them to the Mac with scripts/pull-backups.sh.
# cron (Pi time is New York): 30 2 * * * $HOME/apps/day-trader/scripts/backup.sh >> $HOME/backups/backup.log 2>&1
set -euo pipefail
KEEP="${KEEP:-14}"
DEST="$HOME/backups"
mkdir -p -m 700 "$DEST"
OUT="$DEST/day-trader-$(date +%F).tgz"
# instruments.json is a 24 h cache the bot refetches; the rest is history the weekly review reads
tar czf "$OUT.tmp" -C "$HOME" --exclude='*/instruments.json' data/day-trader .config/day-trader
chmod 600 "$OUT.tmp"
mv "$OUT.tmp" "$OUT"
ls -1t "$DEST"/day-trader-*.tgz | tail -n +"$((KEEP + 1))" | xargs -r rm -f
echo "$(date '+%F %T') wrote $OUT ($(du -h "$OUT" | cut -f1))"
