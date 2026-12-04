#!/usr/bin/env bash
# Build the web image and the task sandbox (dev) image. Secrets are never build args.
# The dev image build installs/registers/handshakes the MCP and verifies npm integrity;
# it fails if the pinned MCP/CLI cannot be installed or does not answer tools/list.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo "run scripts/init_env.sh first"; exit 1; }
set -a; . ./.env; set +a
TAG="$(date +%Y%m%d-%H%M%S)"
DEV_IMAGE="${MODSTUDIO_DEV_IMAGE:-modstudio-devenv:latest}"
DEV_REPO="${DEV_IMAGE%%:*}"

docker build -f docker/devenv.Dockerfile \
  --build-arg AGENT_UID="${MODSTUDIO_AGENT_UID:-1000}" --build-arg AGENT_GID="${MODSTUDIO_AGENT_GID:-1000}" \
  -t "${DEV_REPO}:${TAG}" -t "${DEV_IMAGE}" .
docker compose build web

echo "== seed manifest (MCP tools / game-test status / skills) =="
docker run --rm --network none --entrypoint cat "${DEV_IMAGE}" /opt/modstudio/seed/manifest.json \
  | python3 -c 'import json,sys; m=json.load(sys.stdin); print("claude", m["claude_code_version"]); [print(k, len(v["tools"]), "tools; game_test:", v["game_test"]) for k,v in m["mcp"].items()]; print("skills", [s["name"] for s in m["skills"]])'
if [ "${1:-}" = "--refresh-lock" ]; then
  # After changing config/toolchain.json or config/mcp.json: commit the newly resolved npm lockfile.
  mkdir -p config/npm-lock
  docker run --rm --network none --entrypoint cat "${DEV_IMAGE}" /opt/modstudio/npm/package-lock.json > config/npm-lock/package-lock.json
  docker run --rm --network none --entrypoint cat "${DEV_IMAGE}" /opt/modstudio/npm/package.json > config/npm-lock/package.json
  echo "refreshed config/npm-lock from the new image"
fi
echo "Built ${DEV_REPO}:${TAG} (also tagged ${DEV_IMAGE}). Running tasks keep their image; new tasks use the new one."
