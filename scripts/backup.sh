#!/usr/bin/env bash
# Online backup: consistent SQLite snapshot + projects (source+git, Claude sessions/config,
# uploads), task events/outputs, published artifacts and MCP evidence. Excludes Gradle/MCP caches.
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose exec -T web python -m modstudio.cli backup --dest /backups
ls -lh backups/ | tail -5
