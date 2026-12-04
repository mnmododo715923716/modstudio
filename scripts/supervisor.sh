#!/usr/bin/env bash
# Host supervisor control: start | stop | restart | status | logs | foreground
# Runs on Linux, or inside WSL2 with Docker Desktop WSL integration on Windows.
# Stopping the supervisor does not kill running task containers: they keep running and
# are re-adopted (events resumed from the stored cursor) when it starts again.
set -euo pipefail
cd "$(dirname "$0")/.."
RUN_DIR="${MODSTUDIO_RUN_DIR:-./run}"
PID="$RUN_DIR/supervisor.pid"
LOG="$RUN_DIR/supervisor.log"
mkdir -p "$RUN_DIR"

running() { [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; }

case "${1:-status}" in
  start)
    if running; then echo "supervisor already running (pid $(cat "$PID"))"; exit 0; fi
    docker info >/dev/null 2>&1 || { echo "docker is not reachable from this shell"; exit 1; }
    nohup python3 supervisor/runner_supervisor.py --env-file .env >>"$LOG" 2>&1 &
    echo $! > "$PID"
    sleep 1
    running && echo "supervisor started (pid $(cat "$PID")), log: $LOG" || { echo "supervisor failed, see $LOG"; tail -20 "$LOG"; exit 1; } ;;
  stop)
    if running; then kill -TERM "$(cat "$PID")"; for _ in $(seq 1 20); do running || break; sleep 0.5; done; fi
    running && { echo "force killing"; kill -KILL "$(cat "$PID")"; }
    rm -f "$PID"; echo "supervisor stopped (task containers, if any, keep running and will be re-adopted)" ;;
  restart) "$0" stop; "$0" start ;;
  status)
    if running; then echo "running (pid $(cat "$PID"))"; else echo "not running"; fi
    docker ps --filter label=modstudio.task --format 'table {{.Names}}\t{{.Status}}\t{{.Label "modstudio.project"}}' ;;
  logs) tail -n "${2:-100}" -f "$LOG" ;;
  foreground) exec python3 supervisor/runner_supervisor.py --env-file .env ;;
  *) echo "usage: $0 start|stop|restart|status|logs|foreground"; exit 2 ;;
esac
