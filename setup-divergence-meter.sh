#!/usr/bin/env bash
# Runs the local DivergenceMeter site + API on one port. Nothing is compiled.
#
#   ./setup-divergence-meter.sh up       run in this terminal (ctrl-c to stop)
#   ./setup-divergence-meter.sh start    run detached, survives the terminal
#   ./setup-divergence-meter.sh stop     stop the detached run
#   ./setup-divergence-meter.sh status   is it running?
#
# Server refreshes news every 15 minutes while it runs; needs internet for feeds.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$ROOT"
REPO="${REPO:-https://github.com/FrancescoCaracciolo/DivergenceMeter.git}"
PIDFILE="$ROOT/.divergence-meter.pid"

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

if [ -f "$ROOT/Website/index.html" ]; then
  echo "==> using checkout at $ROOT"
else
  # legacy layout: this script sits next to a DivergenceMeter/ clone
  DEST="$ROOT/DivergenceMeter"
  if [ -d "$DEST/.git" ]; then
    echo "==> updating $DEST"
    git -C "$DEST" pull --ff-only
  elif [ -e "$DEST" ]; then
    echo "error: $DEST exists but is not a git clone; move it away first" >&2
    exit 1
  else
    echo "==> cloning $REPO"
    git clone --depth 1 "$REPO" "$DEST"
  fi
fi

# Optional Python client deps. The local server is stdlib-only, so a missing or
# broken venv must not block running it.
if [ -f "$DEST/src/client/requirements.txt" ]; then
  if [ ! -x "$DEST/.venv/bin/python" ] || ! "$DEST/.venv/bin/python" -c 'import sys' 2>/dev/null; then
    rm -rf "$DEST/.venv"
    if python3 -m venv "$DEST/.venv" 2>/dev/null; then
      echo "==> python client deps"
      "$DEST/.venv/bin/pip" install --quiet --disable-pip-version-check \
        -r "$DEST/src/client/requirements.txt" || echo "warning: client deps failed (server needs none)"
    else
      echo "warning: python3-venv unavailable; skipping optional client deps"
    fi
  fi
fi
[ -x "$DEST/.venv/bin/python" ] && PYTHONPATH="$DEST/src/client" "$DEST/.venv/bin/python" -c \
  'import client; print("client ok ->", client.DivergenceMeterClient("http://localhost:8000").base_url)' \
  || true

SERVER="$ROOT/divergence-meter-local.py"
[ -f "$SERVER" ] || SERVER="$DEST/divergence-meter-local.py"
test -f "$DEST/Website/index.html"

echo
echo "done: $DEST"
echo "local: ./setup-divergence-meter.sh up|start|stop|status"

case "${1:-}" in
  up)
    shift
    exec python3 "$SERVER" "$@" ;;
  start)
    shift
    if running; then echo "already running (pid $(cat "$PIDFILE"))"; exit 0; fi
    PORT="$(sed -n 's/.*--port[= ]\([0-9]\+\).*/\1/p' <<<"$*" | head -1)"
    PORT="${PORT:-8000}"
    mkdir -p "$ROOT/data"
    nohup python3 "$SERVER" "$@" >> "$ROOT/data/server.log" 2>&1 &
    echo $! > "$PIDFILE"
    sleep 1
    if running; then
      echo "started (pid $(cat "$PIDFILE")); http://localhost:$PORT"
      echo "first refresh takes a few seconds; log: $ROOT/data/server.log"
    else
      echo "failed to start; see $ROOT/data/server.log" >&2
      exit 1
    fi ;;
esac
