"""SQLite access and migrations (WAL mode, one connection per operation)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

MIGRATIONS = Path(__file__).parent / "migrations"
TERMINAL_STATES = ("succeeded", "built_untested", "needs_decision", "failed", "cancelled", "timed_out", "interrupted")
ACTIVE_STATES = ("queued", "dispatched", "running", "initializing", "starting_desktop", "building", "repairing",
                 "validating", "starting_game", "testing", "cancelling")
RUNNING_STATES = tuple(s for s in ACTIVE_STATES if s != "queued")

_db_path: Path | None = None
_local = threading.local()
_opened: list[sqlite3.Connection] = []  # every per-thread connection, for close_all()
_opened_lock = threading.Lock()
_generation = 0


def configure(path: Path) -> None:
    global _db_path
    _db_path = path
    path.parent.mkdir(parents=True, exist_ok=True)


def connect() -> sqlite3.Connection:
    """A new connection (migrations, backups); request code uses the per-thread one via query/one/tx."""
    assert _db_path is not None, "db not configured"
    conn = sqlite3.connect(_db_path, timeout=30, isolation_level=None, check_same_thread=False)  # close_all
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _thread_conn() -> sqlite3.Connection:
    """This thread's connection, opened once. Opening a SQLite file costs ~50 ms on a Docker Desktop
    Windows bind mount (0.2 ms on the container filesystem), so one connection per request op capped the
    web at ~70 requests/s (k6, 2026-11-03). Worker threads are long-lived pool threads."""
    cached = getattr(_local, "conn", None)
    if cached is not None and cached[0] == (_db_path, _generation):
        return cached[1]
    if cached is not None:
        _forget(cached[1])  # configure() pointed at another database (tests), or close_all() ran
    conn = connect()
    _local.conn = ((_db_path, _generation), conn)
    with _opened_lock:
        _opened.append(conn)
    return conn


def _forget(conn: sqlite3.Connection) -> None:
    with _opened_lock:
        if conn in _opened:
            _opened.remove(conn)
    try:
        conn.close()
    except sqlite3.Error:
        pass


def close_all() -> None:
    """Close every thread's cached connection (start-up before the database may be moved, tests): Windows
    cannot rename an open file. Threads reopen on next use. Only call when no request is running."""
    global _generation
    with _opened_lock:
        conns, _opened[:] = list(_opened), []
        _generation += 1
    for conn in conns:
        try:
            conn.close()
        except sqlite3.Error:
            pass


@contextmanager
def tx(immediate: bool = True):
    """Explicit transaction; BEGIN IMMEDIATE takes the write lock up front."""
    conn = _thread_conn()
    if conn.in_transaction:
        raise RuntimeError("nested db.tx() on the same thread")
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def query(sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    return _thread_conn().execute(sql, args).fetchall()


def one(sql: str, args: tuple = ()) -> sqlite3.Row | None:
    rows = query(sql, args)
    return rows[0] if rows else None


def migrate() -> list[int]:
    conn = connect()
    applied: list[int] = []
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)")
        done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            version = int(f.name.split("_", 1)[0])
            if version in done:
                continue
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Another process (web worker, CLI) may have applied it while we waited for the write lock.
                if conn.execute("SELECT 1 FROM schema_migrations WHERE version=?", (version,)).fetchone():
                    conn.execute("COMMIT")
                    continue
                for stmt in _split_sql(f.read_text(encoding="utf-8")):
                    conn.execute(stmt)
                conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)", (version, time.time()))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            applied.append(version)
    finally:
        conn.close()
    return applied


def _split_sql(script: str) -> list[str]:
    stmts, buf = [], []
    for line in script.splitlines():
        if line.strip().startswith("--"):
            continue
        buf.append(line)
        if line.rstrip().endswith(";"):
            stmt = "\n".join(buf).strip()
            if stmt:
                stmts.append(stmt)
            buf = []
    tail = "\n".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def jloads(v, default=None):
    if v is None:
        return default
    try:
        return json.loads(v)
    except (TypeError, json.JSONDecodeError):
        return default


def jdumps(v) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)
