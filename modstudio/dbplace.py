"""Where the SQLite database lives, chosen at every start: the data folder (default; on Windows this is the
Windows folder the operator can see and copy) or the compose volume /db (~300x faster on Docker Desktop, see
VERIFICATION §12). A marker in the data folder records which copy is the live one, so switching in either
direction carries the newest data over. While the database is on the volume, it is copied back into the data
folder after every 4 small tasks or 1 big one (BIG_* below); see backup_if_due."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

DB = "modstudio.sqlite"
MARKER = "location.json"
BACKUPS = "volume-backups"
SMALL_TASKS_PER_BACKUP = 4
BIG_FILES = 10  # a task that changed >= 10 files or >= 300 lines (git diff of the task) is a big one,
BIG_LINES = 300  # and so is every project-creation task
KEEP_ASIDE = 3  # renamed old copies (*.moved-*, *.replaced-*) kept per directory

try:
    import fcntl
except ImportError:  # Windows test runs: one process
    fcntl = None

_backup_lock = threading.Lock()


def _files(db: Path) -> list[Path]:
    return [db.with_name(db.name + s) for s in ("", "-wal", "-shm")]


def _stamp(t: float | None = None) -> str:
    t = time.time() if t is None else t
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(t)) + f"-{int(t * 1000) % 1000:03d}"


def _mtime(db: Path) -> float:
    return max((p.stat().st_mtime for p in _files(db) if p.exists()), default=0.0)


@contextmanager
def _flock(folder: Path, name: str):
    """Across web workers and the migrate CLI (all in one container)."""
    if fcntl is None:
        yield
        return
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / name, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def copy_db(src: Path, dst: Path) -> None:
    """Consistent copy through the SQLite online-backup API (reads through the WAL), written to .part first."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_name(dst.name + ".part")
    part.unlink(missing_ok=True)
    s, d = sqlite3.connect(src), sqlite3.connect(part)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    part.replace(dst)


def _set_aside(db: Path, tag: str, stamp: str) -> None:
    for p in _files(db):
        if p.exists():
            p.rename(p.with_name(f"{p.name}.{tag}-{stamp}"))
    for t in ("moved", "replaced"):  # keep the newest KEEP_ASIDE sets of each kind
        aside = list(db.parent.glob(f"{db.name}*.{t}-*"))
        stamps = sorted({p.name.rsplit(f".{t}-", 1)[1] for p in aside}, reverse=True)[:KEEP_ASIDE]
        for p in aside:
            if p.name.rsplit(f".{t}-", 1)[1] not in stamps:
                p.unlink(missing_ok=True)


def read_marker(folder: Path) -> dict | None:
    try:
        m = json.loads((folder / MARKER).read_text(encoding="utf-8"))
        return m if isinstance(m, dict) and isinstance(m.get("dir"), str) else None
    except (OSError, ValueError):
        return None


def _write_marker(folder: Path, d: Path) -> None:
    tmp = folder / (MARKER + ".tmp")
    tmp.write_text(json.dumps({"dir": str(d), "since": time.time()}), encoding="utf-8")
    tmp.replace(folder / MARKER)


def newest_backup(folder: Path) -> Path | None:
    found = sorted((folder / BACKUPS).glob("modstudio-*.sqlite")) if (folder / BACKUPS).is_dir() else []
    return found[-1] if found else None


def reconcile(target_dir: Path, folder: Path, volume: Path | None, keep: int = 10) -> str | None:
    """Make target_dir/modstudio.sqlite the live database, bringing the data from wherever it was live before.
    `folder` is the data-folder database directory, `volume` the volume one (None when not mounted).
    Returns a line for the log when something was moved or restored."""
    folder.mkdir(parents=True, exist_ok=True)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / DB
    with _flock(folder, ".location.lock"):
        places = [d for d in (folder, volume) if d is not None]
        m = read_marker(folder)
        active_dir = Path(m["dir"]) if m and Path(m["dir"]) in places else None
        if active_dir is None:
            # No marker yet (first start of this version): the live copy is the one that exists (the old
            # MODSTUDIO_DB_DIR move renamed the other); with two, the more recently written one.
            live = [d for d in places if (d / DB).exists()]
            active_dir = max(live, key=lambda d: _mtime(d / DB)) if live else target_dir
        active = active_dir / DB
        source, restored = active, False
        if not active.exists() and active_dir == volume:
            # The volume was removed (docker compose down -v, Docker Desktop reset): newest copy in the folder.
            source, restored = newest_backup(folder), True
        if source is None or source == target or not source.exists():
            _write_marker(folder, target_dir)
            if restored and active_dir != target_dir:
                return f"数据库原在 Docker 卷 {volume}，但卷里已没有数据库，且找不到备份；使用 {target}"
            return None
        stamp = _stamp()
        if target.exists():
            _set_aside(target, "replaced", stamp)  # an older copy left from a previous switch
        copy_db(source, target)
        _write_marker(folder, target_dir)  # from here on target is live; a crash before this just copies again
        if not restored:
            _set_aside(source, "moved", stamp)
        if target_dir == volume:
            backup_now(target, folder, "移到 Docker 卷", keep)  # also the starting point for counting tasks
        where = " Docker 卷" if target_dir == volume else "数据文件夹"
        if restored:
            return f"Docker 卷里的数据库不见了：已从备份 {source.name} 恢复到{where} {target}（备份之后的改动无法找回）"
        return f"数据库已从 {source} 移到{where} {target}（旧文件改名为 *.moved-{stamp} 保留）"


# ---- periodic backup while the database is on the volume ----

def classify(kind: str, result: dict | None) -> str:
    if kind == "create":
        return "big"
    ch = (result or {}).get("changes") or {}
    files, lines = int(ch.get("files") or 0), int(ch.get("insertions") or 0) + int(ch.get("deletions") or 0)
    return "big" if files >= BIG_FILES or lines >= BIG_LINES else "small"


def _state(folder: Path) -> dict:
    try:
        return json.loads((folder / BACKUPS / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def pending(conn: sqlite3.Connection, since: float) -> dict:
    """Tasks finished since the last backup, split into small and big."""
    from . import db
    rows = conn.execute(f"SELECT kind, result_json FROM tasks WHERE finished_at > ? AND state IN "
                        f"({','.join('?' * len(db.TERMINAL_STATES))})", (since, *db.TERMINAL_STATES)).fetchall()
    out = {"small": 0, "big": 0}
    for r in rows:
        out[classify(r[0], db.jloads(r[1], None))] += 1
    return out


def backup_now(db_path: Path, folder: Path, reason: str, keep: int) -> Path:
    d = folder / BACKUPS
    d.mkdir(parents=True, exist_ok=True)
    started = time.time()
    dst = d / f"modstudio-{_stamp(started)}.sqlite"
    copy_db(db_path, dst)
    for old in sorted(d.glob("modstudio-*.sqlite"))[:-keep]:
        old.unlink(missing_ok=True)
    tmp = d / "state.json.tmp"
    tmp.write_text(json.dumps({"last_at": started, "file": dst.name, "reason": reason}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(d / "state.json")
    return dst


def backup_if_due(db_path: Path, folder: Path, keep: int) -> Path | None:
    """After a task ends (volume mode only): back up when 1 big or 4 small tasks finished since the last one."""
    with _backup_lock, _flock(folder, ".backup.lock"):
        st = _state(folder)
        since = float(st.get("last_at") or 0)
        conn = sqlite3.connect(db_path, timeout=30)
        try:
            p = pending(conn, since)
        finally:
            conn.close()
        if p["big"]:
            reason = f"{p['big']} 次大调" + (f"、{p['small']} 次微调" if p["small"] else "")
        elif p["small"] >= SMALL_TASKS_PER_BACKUP:
            reason = f"{p['small']} 次微调"
        else:
            return None
        return backup_now(db_path, folder, reason, keep)


def status(db_path: Path, folder: Path, on_volume: bool) -> dict:
    out = {"location": "volume" if on_volume else "folder", "path": str(db_path)}
    if on_volume:
        st = _state(folder)
        out["backups_dir"] = str(folder / BACKUPS)
        out["last_backup"] = st or None
        try:
            conn = sqlite3.connect(db_path, timeout=5)
            try:
                out["pending"] = pending(conn, float(st.get("last_at") or 0))
            finally:
                conn.close()
        except sqlite3.Error:
            out["pending"] = None
        out["rule"] = f"每 {SMALL_TASKS_PER_BACKUP} 次微调或 1 次大调（新建项目，或改动 ≥{BIG_FILES} 个文件 / ≥{BIG_LINES} 行）备份一次"
    return out


def start_backup_thread(db_path: Path, folder: Path, keep: int) -> None:
    def run():
        try:
            dst = backup_if_due(db_path, folder, keep)
            if dst:
                print(f"database backed up to {dst}", flush=True)
        except Exception as exc:  # a backup must never break task finalization
            print(f"database backup failed: {exc!r}", flush=True)
    threading.Thread(target=run, name="db-backup", daemon=True).start()


def on_volume(s) -> bool:
    return s.db_path.parent != s.data_dir / "db"


def startup(s) -> str | None:
    """Web start / CLI: reconcile the chosen location (settings.db_dir set = volume) with the live copy."""
    folder = s.data_dir / "db"
    vol = s.db_dir or s.db_volume_dir
    vol = vol if vol is not None and vol != folder and vol.is_dir() else None
    return reconcile(s.db_path.parent, folder, vol, s.db_backup_keep)


def after_task(s) -> None:
    if on_volume(s):
        start_backup_thread(s.db_path, s.data_dir / "db", s.db_backup_keep)
