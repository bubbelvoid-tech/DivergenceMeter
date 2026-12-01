#!/usr/bin/env bash
# One-file installer: clone this fork and run the fully local meter.
#
#   bash dm-one.sh                 install (or update) + start detached
#   bash dm-one.sh --port 9000     same, different port
#   bash dm-one.sh stop|status
#   DM_HOME=/some/dir bash dm-one.sh
#
# Needs: bash, git, python3 (stdlib only), internet for clone + RSS feeds.
set -euo pipefail

BASE="${DM_HOME:-$HOME/divergence-meter}"
PIDFILE="$BASE/.server.pid"
REPO="${REPO:-https://github.com/bubbelvoid-tech/DivergenceMeter.git}"
SERVER="$BASE/divergence-meter-local.py"

running() { [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

case "${1:-}" in
  stop)
    if running; then kill "$(cat "$PIDFILE")" && rm -f "$PIDFILE" && echo "stopped"; else echo "not running"; fi
    exit 0 ;;
  status)
    if running; then echo "running (pid $(cat "$PIDFILE"))"; else echo "not running"; fi
    exit 0 ;;
esac

for bin in git python3; do
  command -v "$bin" >/dev/null || { echo "missing: $bin" >&2; exit 1; }
done

if [ -d "$BASE/.git" ]; then
  echo "==> updating $BASE"
  git -C "$BASE" pull --ff-only || echo "warning: update failed, using cached copy"
else
  echo "==> cloning $REPO"
  git clone --depth 1 "$REPO" "$BASE"
fi

if running; then
  echo "already running (pid $(cat "$PIDFILE")); stop it first to load updated code"
  exit 0
fi

PORT="$(sed -n 's/.*--port[= ]\([0-9]\+\).*/\1/p' <<<"$*" | head -1)"
PORT="${PORT:-8000}"
mkdir -p "$BASE/data"
nohup python3 "$SERVER" "$@" >> "$BASE/data/server.log" 2>&1 &
echo $! > "$PIDFILE"
sleep 1
if running; then
  echo "started (pid $(cat "$PIDFILE")); http://localhost:$PORT"
  echo "first refresh takes a few seconds; log: $BASE/data/server.log"
  echo "stop: bash dm-one.sh stop"
else
  echo "failed to start; see $BASE/data/server.log" >&2
  exit 1
fi
