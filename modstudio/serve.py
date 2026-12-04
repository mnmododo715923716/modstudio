"""Container entrypoint: migrate (and move the database if its location changed), then run the web workers.
The runtime image is distroless (no shell), so this replaces `sh -c "cli migrate && exec uvicorn ..."`."""
from __future__ import annotations

import os
import sys


def main() -> int:
    from . import cli
    rc = cli.main(["migrate"])
    if rc:
        return rc
    import uvicorn
    try:
        workers = max(1, int(os.environ.get("MODSTUDIO_WEB_WORKERS", "4")))
    except ValueError:
        workers = 4
    # Several processes: one is GIL-bound to ~2 cores (k6, 2026-11-03). All shared state lives in SQLite.
    uvicorn.run("app:app", host="0.0.0.0", port=8000, workers=workers, proxy_headers=True,
                forwarded_allow_ips="127.0.0.1", timeout_graceful_shutdown=10, timeout_keep_alive=30)
    return 0


if __name__ == "__main__":
    sys.exit(main())
