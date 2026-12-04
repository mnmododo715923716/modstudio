#!/usr/bin/env bash
# Unified start: web (Compose) + host supervisor. `docker compose up` alone starts only the web.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo "run scripts/init_env.sh first"; exit 1; }
set -a; . ./.env; set +a
docker image inspect "${MODSTUDIO_DEV_IMAGE:-modstudio-devenv:latest}" >/dev/null 2>&1 || { echo "dev image missing: run scripts/build_images.sh"; exit 1; }
grep -qE '^MODSTUDIO_PROXY_KEY=.{32,}' .env || {  # credential proxy key (security audit finding 6)
  echo "MODSTUDIO_PROXY_KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')" >> .env; echo "generated MODSTUDIO_PROXY_KEY"; }
docker network inspect "${MODSTUDIO_TASK_NETWORK:-modstudio-tasks}" >/dev/null 2>&1 || docker network create "${MODSTUDIO_TASK_NETWORK:-modstudio-tasks}" >/dev/null
docker compose up -d web llmproxy
echo -n "waiting for web"
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:${MODSTUDIO_PORT:-8000}/api/health" >/dev/null 2>&1; then echo " ok"; break; fi
  echo -n "."; sleep 1
done
scripts/supervisor.sh start
echo "Mod Studio: http://${MODSTUDIO_BIND:-127.0.0.1}:${MODSTUDIO_PORT:-8000}/"
echo "First admin (once): docker compose exec web python -m modstudio.cli create-user admin --admin"
