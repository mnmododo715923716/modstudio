#!/usr/bin/env bash
# Sandbox self-checks in a DISPOSABLE container (tmpfs/throwaway volumes, never a real project).
#   scripts/selfcheck.sh offline            versions, settings, claude mcp list, MCP handshake, Xvfb/GLX
#   scripts/selfcheck.sh mcp-call [TOOL]    one real MCP tools/call (default list_minecraft_versions)
#   scripts/selfcheck.sh permissions        bypassPermissions end-to-end (calls the model in .env!)
#   scripts/selfcheck.sh build PROFILE      init + final build of a throwaway project (e.g. forge-1.20.1)
# Reports are written to $MODSTUDIO_HOST_DATA_DIR/selfcheck/<timestamp>-<mode>.json
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
IMAGE="${MODSTUDIO_DEV_IMAGE:-modstudio-devenv:latest}"
OUT="${MODSTUDIO_HOST_DATA_DIR}/selfcheck"; mkdir -p "$OUT"
U="${MODSTUDIO_AGENT_UID:-1000}"; G="${MODSTUDIO_AGENT_GID:-1000}"
O="uid=$U,gid=$G"
mode="${1:-offline}"
stamp="$(date +%Y%m%d-%H%M%S)-$mode"
common=(--rm --user "$U:$G" --read-only --cap-drop ALL --security-opt no-new-privileges:true
  --pids-limit 1024 --memory 8g --cpus 4 --tmpfs /tmp:exec,size=2g,mode=1777
  --tmpfs "/state/claude:$O" --tmpfs "/home/agent:exec,$O" --tmpfs "/cache/mcp:$O" --tmpfs "/task/out:$O")
envf="$(mktemp)"; trap 'rm -f "$envf"' EXIT
python3 - "$envf" <<'EOF'
import sys; sys.path.insert(0, ".")
from supervisor.runner_supervisor import read_dotenv
from modstudio.config import task_container_env
env, pc = task_container_env(read_dotenv(__import__("pathlib").Path(".env")))
open(sys.argv[1], "w").write("".join(f"{k}={v}\n" for k, v in env.items()))
print("provider:", pc.masked())
EOF
chmod 600 "$envf"
case "$mode" in
  offline)     docker run "${common[@]}" --tmpfs "/workspace:exec,$O" "$IMAGE" selfcheck --offline | tee "$OUT/$stamp.json" ;;
  mcp-call)    docker run "${common[@]}" --tmpfs "/workspace:exec,$O" "$IMAGE" selfcheck --mcp-call "${2:-list_minecraft_versions}" | tee "$OUT/$stamp.json" ;;
  permissions) docker run "${common[@]}" --tmpfs "/workspace:exec,$O" --env-file "$envf" "$IMAGE" selfcheck --permissions | tee "$OUT/$stamp.json" ;;
  build)
    vol="ms-selfcheck-$stamp"
    docker volume create "$vol" >/dev/null
    docker run "${common[@]}" -v "$vol:/workspace" -v "ms-selfcheck-gradle-${2}:/cache/gradle" "$IMAGE" selfcheck --build-profile "$2" | tee "$OUT/$stamp.json"
    docker volume rm "$vol" >/dev/null ;;
  *) echo "usage: $0 offline|mcp-call [tool]|permissions|build PROFILE"; exit 2 ;;
esac
