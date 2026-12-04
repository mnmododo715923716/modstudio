#!/usr/bin/env bash
# Stop the supervisor and the web. Running task containers are left alone by default
# (they finish or hit their deadline and are reconciled on the next start).
#   --cancel-tasks   also stop all task containers now (their tasks become interrupted/cancelled)
set -euo pipefail
cd "$(dirname "$0")/.."
scripts/supervisor.sh stop || true
if [ "${1:-}" = "--cancel-tasks" ]; then
  ids=$(docker ps -q --filter label=modstudio.task)
  [ -n "$ids" ] && docker kill $ids >/dev/null && echo "killed task containers: $ids"
fi
docker compose stop web llmproxy
echo "stopped"
