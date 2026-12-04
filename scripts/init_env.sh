#!/usr/bin/env bash
# Create .env from .env.example (once), generate secrets, pick the data dir and UID/GID.
# Idempotent: existing values are never overwritten.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || cp .env.example .env

rand() { python3 -c 'import secrets; print(secrets.token_urlsafe(48))'; }
setkey() {  # setkey KEY VALUE  (only when currently empty)
  local k="$1" v="$2"
  if grep -qE "^${k}=.+" .env; then return; fi
  if grep -qE "^${k}=" .env; then
    python3 - "$k" "$v" <<'EOF'
import sys, re
k, v = sys.argv[1], sys.argv[2]
s = open(".env", encoding="utf-8").read()
s = re.sub(rf"(?m)^{re.escape(k)}=.*$", f"{k}={v}", s, count=1)
open(".env", "w", encoding="utf-8").write(s)
EOF
  else
    echo "${k}=${v}" >> .env
  fi
}

setkey MODSTUDIO_SECRET_KEY "$(rand)"
setkey MODSTUDIO_SUPERVISOR_TOKEN "$(rand)"
setkey MODSTUDIO_PROXY_KEY "$(rand)"
DATA_DIR="${MODSTUDIO_HOST_DATA_DIR:-$HOME/modstudio-data}"
setkey MODSTUDIO_HOST_DATA_DIR "$DATA_DIR"
setkey MODSTUDIO_AGENT_UID "$(id -u)"
setkey MODSTUDIO_AGENT_GID "$(id -g)"
chmod 600 .env

DATA_DIR="$(grep -E '^MODSTUDIO_HOST_DATA_DIR=' .env | cut -d= -f2-)"
mkdir -p "$DATA_DIR" backups
case "$DATA_DIR" in
  /mnt/[a-z]/*) echo "WARNING: $DATA_DIR is on a Windows drive (/mnt/x). Use a WSL2 Linux path for correct permissions and speed." ;;
esac
echo ".env ready. Data dir: $DATA_DIR  (uid $(id -u))"
echo "Next: edit .env (ANTHROPIC_BASE_URL, exactly one of ANTHROPIC_AUTH_TOKEN/ANTHROPIC_API_KEY, ANTHROPIC_MODEL), then scripts/build_images.sh"
