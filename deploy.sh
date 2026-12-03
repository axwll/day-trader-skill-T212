#!/usr/bin/env bash
# Copy this folder to the Raspberry Pi.
# Where to: PI_HOST and PI_DIR in deploy.env next to this script (gitignored;
# see deploy.env.example). Variables already set in the shell win over deploy.env.
#
#   ./deploy.sh              LEAN copy: only what runs (scripts, trader/ data, t212-bot)
#   ./deploy.sh --plugin     also copy the skill files and plugin docs: SKILL.md files,
#                            skill *.example.json templates, README.md, LICENSE,
#                            .claude-plugin/, t212-bot/README.md
#   ./deploy.sh --dry-run    list what would be copied, copy nothing (combine with --plugin)
#   ./deploy.sh --restart    copy, then restart the t212-bot service if it is installed
#   ./deploy.sh --verify     copy nothing: check the Pi's files match this folder (sha256)
# Every deploy ends with the same sha256 check and fails loudly on any mismatch.
# Same-named files on the Pi are overwritten.
#
# Runtime data the Pi writes itself is NOT copied, so a deploy never clobbers it:
#   trader/state/, trader/watchlist*.json, t212-bot/state/, caches, .git, .DS_Store
# Dev-only files are not copied either: tests/, t212-bot/tests/, docs/, .gitignore, deploy.env,
#   t212-bot/.env.example, t212-bot/config.example.json, t212-bot/requirements.txt
# Files that exist only on the Pi are left alone (nothing is deleted there).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"

# Read PI_HOST / PI_DIR from deploy.env without executing it (KEY=VALUE lines, quotes stripped)
env_value() {
  [ -f "$HERE/deploy.env" ] || return 0
  sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$HERE/deploy.env" | tail -1 | sed "s/^[\"']//; s/[\"']\$//"
}
PI_HOST="${PI_HOST:-$(env_value PI_HOST)}"
PI_DIR="${PI_DIR:-$(env_value PI_DIR)}"
if [ -z "$PI_HOST" ] || [ -z "$PI_DIR" ]; then
  echo "Set PI_HOST and PI_DIR first: cp deploy.env.example deploy.env and fill them in." >&2
  exit 2
fi

DRY=0
RESTART=0
PLUGIN=0
VERIFY_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=1 ;;
    --restart) RESTART=1 ;;
    --plugin) PLUGIN=1 ;;
    --verify) VERIFY_ONLY=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

EXCLUDES=(
  --exclude='.git' --exclude='.DS_Store' --exclude='__pycache__' --exclude='*.pyc'
  --exclude='.venv' --exclude='._*'
  --exclude='./trader/state' --exclude='./trader/watchlist.json'
  --exclude='./trader/watchlist_affordable.json'
  --exclude='./t212-bot/state' --exclude='./deploy.sh'
  # dev-only files: not needed to run anything on the Pi
  --exclude='./tests' --exclude='./t212-bot/tests' --exclude='./docs'
  --exclude='.gitignore' --exclude='./deploy.env' --exclude='./deploy.env.example'
  --exclude='./t212-bot/.env.example'
  --exclude='./t212-bot/config.example.json' --exclude='./t212-bot/requirements.txt'
)
if [ "$PLUGIN" = 0 ]; then
  # lean: no script reads these at run time
  EXCLUDES+=(
    --exclude='./trader-*/SKILL.md' --exclude='./trader-*/*.example.json'
    --exclude='./README.md' --exclude='./LICENSE' --exclude='./.claude-plugin'
    --exclude='./t212-bot/README.md'
  )
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
BUNDLE="$WORK/day-trader-skill.tgz"

# COPYFILE_DISABLE stops macOS tar adding ._ resource-fork files; --no-xattrs and
# --no-mac-metadata drop macOS attributes (com.apple.provenance) that the Pi's GNU tar
# would warn about ("Ignoring unknown extended header keyword")
( cd "$HERE" && COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata -czf "$BUNDLE" "${EXCLUDES[@]}" . )

# sha256 of every file in the bundle, in sha256sum's "<hash>  <path>" format
MANIFEST="$WORK/manifest.sha256"
( cd "$HERE" && tar -tzf "$BUNDLE" | grep -v '/$' | sed 's|^\./||' | sort | while IFS= read -r f; do
    shasum -a 256 "$f"
  done ) > "$MANIFEST"

verify() {
  echo "Verifying $(wc -l < "$MANIFEST" | tr -d ' ') files on the Pi (sha256) ..."
  if ssh "$PI_HOST" "cd '$PI_DIR' && sha256sum --check --quiet -" < "$MANIFEST"; then
    echo "VERIFIED: every file on the Pi matches this folder."
  else
    echo "VERIFY FAILED: the files listed above are missing or differ on the Pi." >&2
    exit 1
  fi
}

if [ "$VERIFY_ONLY" = 1 ]; then
  verify
  exit 0
fi

if [ "$DRY" = 1 ]; then
  echo "Would copy ($([ "$PLUGIN" = 1 ] && echo plugin || echo lean)) to $PI_HOST:$PI_DIR :"
  tar -tzf "$BUNDLE" | grep -v '/$' | sed 's|^\./||' | sort
  exit 0
fi

if [ -f "$HERE/t212-bot/.env" ] && grep -q 'PASTE_YOUR_T212' "$HERE/t212-bot/.env"; then
  echo "NOTE: t212-bot/.env still has placeholder API keys. The bot will fail auth until you fill them in."
fi

echo "Copying bundle to $PI_HOST ..."
scp -q "$BUNDLE" "$PI_HOST:/tmp/day-trader-skill.tgz"

echo "Unpacking into $PI_DIR ..."
ssh "$PI_HOST" bash -s -- "$PI_DIR" <<'REMOTE'
set -euo pipefail
DIR="$1"
mkdir -p "$DIR"
tar -xzf /tmp/day-trader-skill.tgz -C "$DIR" --no-same-owner
rm -f /tmp/day-trader-skill.tgz
[ -f "$DIR/t212-bot/.env" ] && chmod 600 "$DIR/t212-bot/.env"
mkdir -p "$HOME/data/day-trader/plans/default" "$HOME/data/day-trader/state/default" \
  "$HOME/data/day-trader/reports/weekly"
mkdir -p -m 700 "$HOME/.config/day-trader"
echo "Deployed to $DIR"
REMOTE

verify

if [ "$RESTART" = 1 ]; then
  # -t: sudo may ask for the Pi password
  ssh -t "$PI_HOST" 'if systemctl cat t212-bot >/dev/null 2>&1; then sudo systemctl restart t212-bot && systemctl --no-pager status t212-bot | head -5; else echo "t212-bot service not installed yet (see t212-bot/README.md)"; fi'
fi
echo "Done."
