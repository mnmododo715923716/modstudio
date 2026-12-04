#!/usr/bin/env bash
# MCP install/registration/handshake check against the built dev image (disposable container).
# Shows: the seed manifest from build time, `claude mcp list` / `claude mcp get` at run time,
# a fresh initialize + tools/list, and optionally one real tool call.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
IMAGE="${MODSTUDIO_DEV_IMAGE:-modstudio-devenv:latest}"
U="${MODSTUDIO_AGENT_UID:-1000}"; G="${MODSTUDIO_AGENT_GID:-1000}"; O="uid=$U,gid=$G"
docker run --rm --user "$U:$G" --read-only --cap-drop ALL --tmpfs /tmp:exec,mode=1777 \
  --tmpfs "/state/claude:$O" --tmpfs "/home/agent:exec,$O" --tmpfs "/cache/mcp:$O" --tmpfs "/workspace:$O" \
  "$IMAGE" bash -c '
    echo "== claude mcp list"; claude mcp list
    echo "== claude mcp get minecraft-dev"; claude mcp get minecraft-dev
    echo "== handshake"; python -m runner.mcp_probe --server minecraft-dev '"${1:+--call $1}"' | python -c "import json,sys; d=json.load(sys.stdin); print(\"ok\", d[\"ok\"], d.get(\"serverInfo\")); print(\"tools\", [t[\"name\"] for t in d.get(\"tools\", [])]); print(\"game_test\", d[\"game_test\"]); print(\"call\", json.dumps(d.get(\"call\"), ensure_ascii=False)[:800])"'
