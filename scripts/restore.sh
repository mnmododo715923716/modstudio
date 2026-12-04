#!/usr/bin/env bash
# Restore a backup archive into a NEW, EMPTY data directory, then point .env at it.
#   scripts/restore.sh backups/modstudio-data-YYYYmmdd-HHMMSS.tar.gz /home/you/modstudio-data-restored
set -euo pipefail
cd "$(dirname "$0")/.."
ARCHIVE="$1"; TARGET="$2"
[ -e "$TARGET" ] && [ -n "$(ls -A "$TARGET" 2>/dev/null)" ] && { echo "refusing: $TARGET is not empty"; exit 1; }
scripts/stop.sh || true
mkdir -p "$TARGET"
python3 - "$ARCHIVE" "$TARGET" <<'EOF'
import sys, tarfile
with tarfile.open(sys.argv[1], "r:gz") as tf:
    tf.extractall(sys.argv[2], filter="data")
print("extracted into", sys.argv[2])
EOF
echo "Now set MODSTUDIO_HOST_DATA_DIR=$TARGET in .env and run scripts/start.sh (migrations run automatically)."
