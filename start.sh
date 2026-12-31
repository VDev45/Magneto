#!/usr/bin/env bash
# Start the local Magneto stream-validation stack:
#   qBittorrent (Docker) -> console/API (uvicorn) -> Cloudflare quick tunnel
#
# Usage:
#   ./start.sh              start (or restart) everything
#   ./start.sh --stop       stop the tunnel, console, and qBittorrent
#   ./start.sh --no-tunnel  start without Cloudflare tunnel
#   ./start.sh --help
#
# Environment overrides:
#   PORT=8000               console/API port
#   QBIT_PASSWORD=...       qBittorrent WebUI password (otherwise cached/scraped)
#   MAGNET='magnet:?...'    optional magnet to POST after startup
#   MAGNETO_RUN_DIR=...     where logs, PID files, and cloudflared live

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXPERIMENT_DIR="$REPO_ROOT/experiments/stream-validation"
COMPOSE_FILE="$EXPERIMENT_DIR/docker-compose.yml"
RUN_DIR="${MAGNETO_RUN_DIR:-$REPO_ROOT/.magneto-run}"
VENV_DIR="$REPO_ROOT/.venv"
PORT="${PORT:-8000}"
QBIT_USERNAME="${QBIT_USERNAME:-admin}"
QBIT_URL="${QBIT_URL:-http://127.0.0.1:8080}"
QBIT_CONTAINER="${QBIT_CONTAINER:-magneto-qbittorrent}"
PASSWORD_CACHE="$RUN_DIR/qbit-password"
CONSOLE_LOG="$RUN_DIR/console.log"
TUNNEL_LOG="$RUN_DIR/tunnel.log"
CONSOLE_PID="$RUN_DIR/console.pid"
TUNNEL_PID="$RUN_DIR/tunnel.pid"
CLOUDFLARED="$RUN_DIR/cloudflared"
DOWNLOADS_DIR="$EXPERIMENT_DIR/downloads"

START_TUNNEL=1
DO_STOP=0
MAGNET="${MAGNET:-}"
QBIT_PASSWORD="${QBIT_PASSWORD:-}"
QBIT_PASSWORD_SOURCE=""
CACHE_PASSWORD=0
ENV_PASSWORD_SET=0
[ -n "$QBIT_PASSWORD" ] && ENV_PASSWORD_SET=1

usage() {
  sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
}

for arg in "$@"; do
  case "$arg" in
    --stop) DO_STOP=1 ;;
    --no-tunnel) START_TUNNEL=0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $arg" >&2; usage >&2; exit 2 ;;
  esac
done

log() { printf '[start.sh] %s\n' "$*"; }
warn() { printf '[start.sh] WARNING: %s\n' "$*" >&2; }
die() { printf '[start.sh] ERROR: %s\n' "$*" >&2; exit 1; }

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "Missing required command: $1"
}

# Stop processes from a previous run (ours, or the workflow's leftovers).
stop_processes() {
  log "Stopping previous console and tunnel processes..."
  if [ -f "$TUNNEL_PID" ]; then
    kill "$(cat "$TUNNEL_PID")" 2>/dev/null || true
    rm -f "$TUNNEL_PID"
  fi
  if [ -f "$CONSOLE_PID" ]; then
    kill "$(cat "$CONSOLE_PID")" 2>/dev/null || true
    rm -f "$CONSOLE_PID"
  fi
  # Anchor on argv[0] so a shell whose command line merely mentions these
  # strings (including our own caller) is not killed.
  pkill -f "^[^ ]*cloudflared tunnel" 2>/dev/null || true
  pkill -f "^[^ ]*python[^ ]* -m uvicorn (console|main):app" 2>/dev/null || true
  sleep 1
  # Escalate if something ignored SIGTERM.
  pkill -9 -f "^[^ ]*cloudflared tunnel" 2>/dev/null || true
  pkill -9 -f "^[^ ]*python[^ ]* -m uvicorn (console|main):app" 2>/dev/null || true
}

stop_qbit() {
  if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    log "Stopping qBittorrent..."
    docker compose -f "$COMPOSE_FILE" down --remove-orphans >/dev/null 2>&1 || true
  fi
}

if [ "$DO_STOP" -eq 1 ]; then
  stop_processes
  stop_qbit
  log "Stopped."
  exit 0
fi

# Capture a password we already know before tearing down the old container,
# because a persisted qbit-config/ means the new container log will not print
# the temporary password again.
scrape_password_from_logs() {
  docker logs "$QBIT_CONTAINER" 2>&1 \
    | sed -n 's/.*session: *\([A-Za-z0-9~]\{6,\}\).*/\1/p' | head -1 || true
}

if [ -z "$QBIT_PASSWORD" ] && [ -f "$PASSWORD_CACHE" ]; then
  QBIT_PASSWORD="$(cat "$PASSWORD_CACHE")"
  QBIT_PASSWORD_SOURCE="cache ($PASSWORD_CACHE)"
fi
if [ -z "$QBIT_PASSWORD" ] && command -v docker >/dev/null 2>&1; then
  existing_pw="$(scrape_password_from_logs)"
  if [ -n "$existing_pw" ]; then
    QBIT_PASSWORD="$existing_pw"
    QBIT_PASSWORD_SOURCE="existing container log"
    CACHE_PASSWORD=1
  fi
fi

mkdir -p "$RUN_DIR"
mkdir -p "$DOWNLOADS_DIR"
chmod 700 "$RUN_DIR" 2>/dev/null || true

require_cmd docker
require_cmd curl
require_cmd python3

python3 -c 'import sys; assert sys.version_info >= (3, 11), sys.version' \
  || die "Python 3.11+ is required (found $(python3 --version 2>&1))."
docker info >/dev/null 2>&1 || die "Docker daemon is not running."
docker compose version >/dev/null 2>&1 || die "docker compose is not available."

stop_processes

# --- Python environment and unit tests -------------------------------------
if [ ! -x "$VENV_DIR/bin/python" ]; then
  log "Creating virtual environment at $VENV_DIR..."
  python3 -m venv "$VENV_DIR"
fi
req_hash="$(sha256sum "$EXPERIMENT_DIR/requirements.txt" | awk '{print $1}')"
req_stamp="$RUN_DIR/requirements.sha256"
if [ ! -f "$req_stamp" ] || [ "$(cat "$req_stamp")" != "$req_hash" ]; then
  log "Installing Python dependencies..."
  "$VENV_DIR/bin/python" -m pip install --quiet --upgrade pip
  "$VENV_DIR/bin/python" -m pip install --quiet -r "$EXPERIMENT_DIR/requirements.txt"
  printf '%s\n' "$req_hash" > "$req_stamp"
fi

log "Running unit tests..."
(cd "$EXPERIMENT_DIR" && "$VENV_DIR/bin/python" -m unittest discover -s . -t . >/dev/null)

# --- qBittorrent ------------------------------------------------------------
log "Restarting qBittorrent (keeping qbit-config/ and downloads/)..."
docker compose -f "$COMPOSE_FILE" down --remove-orphans >/dev/null 2>&1 || true
if ! docker compose -f "$COMPOSE_FILE" up -d >/dev/null 2>&1; then
  log "docker compose up failed; trying image pull first..."
  pulled=0
  for attempt in $(seq 1 5); do
    if docker compose -f "$COMPOSE_FILE" pull -q; then
      pulled=1
      break
    fi
    warn "image pull attempt $attempt/5 failed; retrying..."
    sleep $((attempt * 5))
  done
  [ "$pulled" -eq 1 ] || die "Could not pull the qBittorrent image."
  docker compose -f "$COMPOSE_FILE" up -d >/dev/null || die "Could not start qBittorrent."
fi

log "Waiting for qBittorrent WebUI at $QBIT_URL..."
qbit_up=0
for i in $(seq 1 60); do
  if curl -sf -o /dev/null "$QBIT_URL/"; then
    qbit_up=1
    break
  fi
  sleep 1
done
if [ "$qbit_up" -ne 1 ]; then
  docker logs --tail 40 "$QBIT_CONTAINER" >&2 || true
  die "qBittorrent WebUI never answered."
fi

try_qbit_login() {
  curl -s -o /dev/null -w '%{http_code}' \
    -H "Referer: $QBIT_URL/" \
    -d "username=$QBIT_USERNAME&password=$1" \
    "$QBIT_URL/api/v2/auth/login" || true
}

# qBittorrent 5.x mints a fresh temporary password on each container start
# until a permanent one is set in WebUI preferences, so a cached password can
# go stale across restarts. Prefer the newest log password when the cached one
# is rejected, unless the user supplied QBIT_PASSWORD explicitly.
new_pw="$(scrape_password_from_logs)"
if [ "$ENV_PASSWORD_SET" -eq 1 ]; then
  QBIT_PASSWORD_SOURCE="environment (QBIT_PASSWORD)"
elif [ -n "$new_pw" ]; then
  QBIT_PASSWORD="$new_pw"
  QBIT_PASSWORD_SOURCE="container log (new temporary password)"
  CACHE_PASSWORD=1
elif [ -n "$QBIT_PASSWORD" ]; then
  QBIT_PASSWORD_SOURCE="cache ($PASSWORD_CACHE)"
else
  QBIT_PASSWORD="adminadmin"
  QBIT_PASSWORD_SOURCE="fallback default (set QBIT_PASSWORD to override)"
fi

log "Verifying qBittorrent login (password source: $QBIT_PASSWORD_SOURCE)..."
login_code="$(try_qbit_login "$QBIT_PASSWORD")"
if [ "$login_code" != "200" ] && [ "$login_code" != "204" ] && [ "$ENV_PASSWORD_SET" -eq 0 ] \
   && [ -n "$new_pw" ] && [ "$new_pw" != "$QBIT_PASSWORD" ]; then
  QBIT_PASSWORD="$new_pw"
  QBIT_PASSWORD_SOURCE="container log (new temporary password)"
  CACHE_PASSWORD=1
  login_code="$(try_qbit_login "$QBIT_PASSWORD")"
fi
if [ "$login_code" != "200" ] && [ "$login_code" != "204" ]; then
  if [ "$login_code" = "403" ] || [ "$login_code" = "401" ]; then
    die "qBittorrent rejected the password (HTTP $login_code). Set QBIT_PASSWORD if you changed it, or remove $PASSWORD_CACHE."
  fi
  die "Unexpected qBittorrent login response: HTTP ${login_code:-none}."
fi
if [ "$CACHE_PASSWORD" -eq 1 ] && [ -n "$QBIT_PASSWORD" ]; then
  (umask 077 && printf '%s\n' "$QBIT_PASSWORD" > "$PASSWORD_CACHE")
fi

# --- Console / API ----------------------------------------------------------
log "Starting console API on port $PORT..."
cd "$EXPERIMENT_DIR"
LOCAL_SAVE_PATH="$DOWNLOADS_DIR" \
QBIT_PASSWORD="$QBIT_PASSWORD" \
QBIT_USERNAME="$QBIT_USERNAME" \
QBIT_URL="$QBIT_URL" \
nohup "$VENV_DIR/bin/python" -m uvicorn console:app \
  --host 0.0.0.0 --port "$PORT" > "$CONSOLE_LOG" 2>&1 &
echo $! > "$CONSOLE_PID"

console_up=0
for i in $(seq 1 30); do
  if curl -sf -o /dev/null "http://127.0.0.1:$PORT/console"; then
    console_up=1
    break
  fi
  sleep 1
done
if [ "$console_up" -ne 1 ]; then
  tail -n 60 "$CONSOLE_LOG" >&2 || true
  stop_processes
  die "Console failed to start."
fi

if [ -n "$MAGNET" ]; then
  log "Submitting MAGNET to the console..."
  body_file="$RUN_DIR/task-body.json"
  MAGNET="$MAGNET" python3 -c 'import json, os; print(json.dumps({"magnet": os.environ["MAGNET"]}))' > "$body_file"
  if ! curl -fsS -X POST "http://127.0.0.1:$PORT/tasks" \
      -H 'Content-Type: application/json' --data-binary @"$body_file" \
      | tee "$RUN_DIR/task.json" >/dev/null; then
    warn "POST /tasks failed; the console is still up."
  else
    log "Task created: $(jq -r '.id // "unknown"' "$RUN_DIR/task.json" 2>/dev/null || echo unknown)"
  fi
fi

# --- Cloudflare quick tunnel ------------------------------------------------
if [ "$START_TUNNEL" -eq 1 ]; then
  if [ ! -x "$CLOUDFLARED" ]; then
    log "Downloading cloudflared..."
    curl -fsSL --retry 3 -o "$CLOUDFLARED" \
      https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
    chmod +x "$CLOUDFLARED"
  fi

  log "Starting Cloudflare quick tunnel..."
  nohup "$CLOUDFLARED" tunnel --no-autoupdate --url "http://127.0.0.1:$PORT" \
    > "$TUNNEL_LOG" 2>&1 &
  echo $! > "$TUNNEL_PID"

  tunnel_url=""
  for i in $(seq 1 30); do
    tunnel_url="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$TUNNEL_LOG" | head -1 || true)"
    [ -n "$tunnel_url" ] && break
    sleep 2
  done
  if [ -z "$tunnel_url" ]; then
    tail -n 40 "$TUNNEL_LOG" >&2 || true
    stop_processes
    die "Cloudflare tunnel never published a URL."
  fi

  log "Waiting for tunnel to become reachable..."
  code=""
  for i in $(seq 1 20); do
    code="$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$tunnel_url/console" || true)"
    [ "$code" = "200" ] && break
    sleep 3
  done
  if [ "$code" != "200" ]; then
    tail -n 30 "$TUNNEL_LOG" >&2 || true
    die "Tunnel published $tunnel_url but /console did not return 200."
  fi

  echo
  echo "  Console: $tunnel_url/console"
  echo "  API docs: http://127.0.0.1:$PORT/docs"
  echo "  (quick tunnel has no auth; stop with ./start.sh --stop)"
else
  echo
  echo "  Console: http://127.0.0.1:$PORT/console"
  echo "  API docs: http://127.0.0.1:$PORT/docs"
fi
echo "  Logs:    $CONSOLE_LOG and $TUNNEL_LOG"
