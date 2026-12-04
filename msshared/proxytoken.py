"""Per-task tokens for the model credential proxy (security audit 2026-11-07, finding 6). Stdlib only: used
by the host supervisor (mints) and by modstudio.llmproxy (verifies).

A token names one task and an expiry (the task deadline plus a margin) and is signed with MODSTUDIO_PROXY_KEY,
which only the supervisor and the proxy know. The real provider key never enters a task container; the token
it gets is useless outside the platform's internal task network and after the task's deadline."""
from __future__ import annotations

import hashlib
import hmac
import re
import time

PREFIX = "msp1"
TOKEN_RE = re.compile(r"^msp1\.([0-9a-f]{32})\.(\d{10,12})\.([0-9a-f]{40})$")
MIN_KEY_LEN = 32


def _sig(key: str, task_id: str, exp: int) -> str:
    return hmac.new(key.encode(), f"{PREFIX}.{task_id}.{exp}".encode(), hashlib.sha256).hexdigest()[:40]


def mint(key: str, task_id: str, expires_at: float) -> str:
    if len(key) < MIN_KEY_LEN:
        raise ValueError("MODSTUDIO_PROXY_KEY missing or shorter than 32 characters")
    exp = int(expires_at)
    return f"{PREFIX}.{task_id}.{exp}.{_sig(key, task_id, exp)}"


def verify(key: str, token: str, now: float | None = None) -> str | None:
    """The task id for a valid, unexpired token; None otherwise."""
    m = TOKEN_RE.match(token or "")
    if not m or len(key) < MIN_KEY_LEN:
        return None
    task_id, exp = m.group(1), int(m.group(2))
    if not hmac.compare_digest(m.group(3), _sig(key, task_id, exp)):
        return None
    if (now if now is not None else time.time()) > exp:
        return None
    return task_id
