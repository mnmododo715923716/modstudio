"""Data directory layout. Every path is derived from validated hex IDs, never from user paths.

DATA_DIR/
  db/modstudio.sqlite                  web only
  projects/<pid>/workspace/            -> task container /workspace (rw)
  projects/<pid>/claude/               -> /state/claude  (CLAUDE_CONFIG_DIR, sessions) (rw)
  projects/<pid>/home/                 -> /home/agent (venv, npm prefix, caches) (rw)
  projects/<pid>/gradle/               -> /cache/gradle (rw, per project)
  projects/<pid>/mcp-cache/            -> /cache/mcp (rw, per project)
  projects/<pid>/uploads/              web only (copied into tasks/<tid>/in/uploads)
  tasks/<tid>/in/                      -> /task/in (ro): task.json, uploads/, cancel
  tasks/<tid>/out/                     -> /task/out (rw): events.jsonl, builds/, mcp/
  artifacts/<pid>/<build_no>/          web only: published jars, logs, test evidence
  shared/gradle-ro/                    optional read-only pre-warmed dependency cache
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from msshared.ids import HEX_ID_RE

PROJECT_SUBDIRS = ("workspace", "claude", "home", "gradle", "mcp-cache", "uploads")


def _check(i: str) -> str:
    if not HEX_ID_RE.match(i or ""):
        raise ValueError("invalid id")
    return i


class Layout:
    def __init__(self, data_dir: Path):
        self.data = Path(data_dir)

    def project(self, pid: str) -> Path:
        return self.data / "projects" / _check(pid)

    def project_dir(self, pid: str, sub: str) -> Path:
        assert sub in PROJECT_SUBDIRS
        return self.project(pid) / sub

    def task(self, tid: str) -> Path:
        return self.data / "tasks" / _check(tid)

    def task_in(self, tid: str) -> Path:
        return self.task(tid) / "in"

    def task_out(self, tid: str) -> Path:
        return self.task(tid) / "out"

    def artifacts(self, pid: str) -> Path:
        return self.data / "artifacts" / _check(pid)

    def ensure_project(self, pid: str) -> None:
        for sub in PROJECT_SUBDIRS:
            self.project_dir(pid, sub).mkdir(parents=True, exist_ok=True)
        self.artifacts(pid).mkdir(parents=True, exist_ok=True)

    def ensure_task(self, tid: str) -> None:
        (self.task_in(tid) / "uploads").mkdir(parents=True, exist_ok=True)
        self.task_out(tid).mkdir(parents=True, exist_ok=True)


def inside(base: Path, candidate: Path) -> bool:
    """True if candidate resolves under base and no component is a symlink."""
    try:
        base_r = base.resolve(strict=True)
        cand_r = candidate.resolve(strict=True)
    except (FileNotFoundError, RuntimeError, OSError):
        return False
    if cand_r != base_r and base_r not in cand_r.parents:
        return False
    p = candidate
    while True:
        if p.is_symlink():
            return False
        if p == base or p.parent == p:
            break
        p = p.parent
    return True


def dir_size(path: Path, limit_files: int = 500000) -> int:
    """Bytes in regular files under path (symlinks not followed). Uses the directory listing's file types,
    so only files cost a stat: on a Docker Desktop bind mount every filesystem call is slow."""
    total, n, stack = 0, 0, [str(path)]
    while stack:
        try:
            it = os.scandir(stack.pop())
        except OSError:
            continue
        with it:
            for e in it:
                n += 1
                if n > limit_files:
                    return total
                try:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        total += e.stat(follow_symlinks=False).st_size
                except OSError:
                    pass
    return total


class DirSizeCache:
    """Stale-while-revalidate directory sizes for the project disk quota. Walking a project (≈1600 files)
    over a Docker Desktop bind mount took 35 s, inside the task-submit request; now the request uses the
    last measured size and a background thread re-measures. Unknown (first ever) counts as within quota."""

    def __init__(self, ttl_s: float = 600):
        self.ttl_s = ttl_s
        self._sizes: dict[str, tuple[float, int]] = {}
        self._running: set[str] = set()
        self._lock = threading.Lock()

    def get(self, path: Path) -> int | None:
        key = str(path)
        with self._lock:
            hit = self._sizes.get(key)
        if hit is None or time.time() - hit[0] > self.ttl_s:
            self.refresh(path)
        return hit[1] if hit else None

    def refresh(self, path: Path, wait: bool = False) -> None:
        key = str(path)
        if wait:  # measure now, even if a background measurement is in flight
            size = dir_size(path)
            with self._lock:
                self._sizes[key] = (time.time(), size)
            return
        with self._lock:
            if key in self._running:
                return
            self._running.add(key)

        def run():
            try:
                size = dir_size(path)
                with self._lock:
                    self._sizes[key] = (time.time(), size)
            finally:
                with self._lock:
                    self._running.discard(key)
        threading.Thread(target=run, name="dir-size", daemon=True).start()


DIR_SIZES = DirSizeCache()
