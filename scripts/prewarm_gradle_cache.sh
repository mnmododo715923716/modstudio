#!/usr/bin/env bash
# Trusted pre-warming of Gradle homes per profile (admin only; no agent involved):
# builds each profile's pinned template in a disposable sandbox container with a fresh Gradle
# home, retrying network failures, and keeps that Gradle home as the seed:
#   * volume mode (MODSTUDIO_CACHE_VOLUMES=1): Docker volume ms-gradle-seed-<profile>
#   * bind mode: $MODSTUDIO_HOST_DATA_DIR/shared/gradle-seed/<profile>/
# The supervisor copies the seed into a project's OWN cache the first time that cache is created;
# projects never share a writable cache. Re-run after changing profiles or the dev image.
#   scripts/prewarm_gradle_cache.sh [profile ...]     (default: the three first-batch profiles)
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
IMAGE="${MODSTUDIO_DEV_IMAGE:-modstudio-devenv:latest}"
U="${MODSTUDIO_AGENT_UID:-1000}"; G="${MODSTUDIO_AGENT_GID:-1000}"; O="uid=$U,gid=$G"
PROFILES=("$@"); [ ${#PROFILES[@]} -gt 0 ] || PROFILES=(forge-1.20.1 neoforge-1.21.1 fabric-1.20.1)
for p in "${PROFILES[@]}"; do
  vol="ms-gradle-seed-$p"
  docker volume rm "$vol" >/dev/null 2>&1 || true
  docker volume create --label modstudio.seed="$p" "$vol" >/dev/null
  ok=0
  for attempt in 1 2 3; do
    ws="ms-prewarm-ws-$p-$attempt"
    docker volume create "$ws" >/dev/null
    if docker run --rm --user "$U:$G" --read-only --cap-drop ALL --security-opt no-new-privileges:true --memory 8g --cpus 4 \
         --tmpfs /tmp:exec,size=2g,mode=1777 --tmpfs "/state/claude:$O" --tmpfs "/home/agent:exec,$O" --tmpfs "/cache/mcp:$O" \
         --tmpfs "/task/out:$O" -v "$ws:/workspace" -v "$vol:/cache/gradle" "$IMAGE" selfcheck --build-profile "$p" >"/tmp/prewarm-$p.json"; then
      ok=1
    fi
    docker volume rm "$ws" >/dev/null
    [ $ok = 1 ] && break
    echo "$p: build attempt $attempt failed (see /tmp/prewarm-$p.json); retrying"
  done
  [ $ok = 1 ] || { echo "$p: prewarm FAILED"; exit 1; }
  if [ "${MODSTUDIO_CACHE_VOLUMES:-0}" != "1" ]; then
    dest="${MODSTUDIO_HOST_DATA_DIR}/shared/gradle-seed/$p"
    rm -rf "$dest"; mkdir -p "$dest"
    docker run --rm --user "$U:$G" -v "$vol:/from:ro" -v "$dest:/to" --entrypoint sh "$IMAGE" -c 'cp -a /from/. /to/'
    docker volume rm "$vol" >/dev/null
    echo "$p: seed written to $dest"
  else
    echo "$p: seed volume $vol ready"
  fi
done
