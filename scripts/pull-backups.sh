#!/usr/bin/env bash
# On the Mac: copy the Pi's nightly backups (scripts/backup.sh) to ~/pi-backups/nightly/.
# Run it now and then; files already copied are skipped. Uses PI_HOST from deploy.env.
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
PI_HOST="${PI_HOST:-$(sed -n 's/^[[:space:]]*PI_HOST[[:space:]]*=[[:space:]]*//p' "$HERE/deploy.env" | tail -1 | tr -d "\"'")}"
[ -n "$PI_HOST" ] || { echo "Set PI_HOST in deploy.env" >&2; exit 2; }
DEST="$HOME/pi-backups/nightly"
mkdir -p "$DEST"
rsync -a --ignore-existing "$PI_HOST:backups/day-trader-*.tgz" "$DEST/"
ls -1t "$DEST" | head -5
