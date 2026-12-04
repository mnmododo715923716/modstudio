"""Append-only JSONL event outbox at /task/out/events.jsonl.

The host supervisor tails this file and forwards events (with their seq numbers)
to the control program, which de-duplicates on (task_id, seq).
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

MAX_FIELD = 16000


def _clip(v, limit=MAX_FIELD):
    if isinstance(v, str) and len(v) > limit:
        return v[:limit] + f"…[截断 {len(v) - limit} 字符]"
    if isinstance(v, dict):
        return {k: _clip(x, limit) for k, x in v.items()}
    if isinstance(v, list):
        return [_clip(x, limit) for x in v[:200]]
    return v


class Outbox:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._seq = 0
        if self.path.exists():
            last = b""
            with self.path.open("rb") as f:
                for line in f:
                    last = line
                    try:
                        ev = json.loads(line)  # invalid UTF-8 / JSON: ValueError
                    except ValueError:
                        continue
                    if isinstance(ev, dict) and type(ev.get("seq")) is int:
                        self._seq = max(self._seq, ev["seq"])
            if last and not last.endswith(b"\n"):
                # The previous writer was killed mid-line: terminate that fragment so the next event starts on its
                # own line (the supervisor skips the fragment as one invalid line).
                with self.path.open("ab") as f:
                    f.write(b"\n")

    def emit(self, type_: str, **data) -> int:
        with self._lock:
            self._seq += 1
            rec = {"seq": self._seq, "ts": time.time(), "type": type_, "data": _clip(data)}
            line = json.dumps(rec, ensure_ascii=False) + "\n"
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            return self._seq

    def phase(self, name: str, detail: str = "") -> int:
        return self.emit("phase", phase=name, detail=detail)
