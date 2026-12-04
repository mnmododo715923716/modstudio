import time
import json
import sqlite3
import threading

import pytest

from modstudio import db, dbplace


def _mkdb(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
    c.execute("DELETE FROM t")
    c.execute("INSERT INTO t VALUES (?)", (value,))
    c.commit()
    c.close()  # at web start nothing holds the file open (Windows cannot rename an open file)


def _val(path):
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT v FROM t").fetchone()[0]
    finally:
        c.close()


def test_switching_location_carries_the_newest_database_both_ways(tmp_path):
    folder, volume = tmp_path / "data" / "db", tmp_path / "volume"
    volume.mkdir()
    _mkdb(folder / dbplace.DB, "v1")  # an existing install: database in the folder, no marker yet
    assert dbplace.reconcile(folder, folder, volume) is None  # default: stays where it is
    assert dbplace.read_marker(folder)["dir"] == str(folder)

    assert "Docker 卷" in dbplace.reconcile(volume, folder, volume)  # start with -Db volume
    assert _val(volume / dbplace.DB) == "v1"
    assert not (folder / dbplace.DB).exists() and list(folder.glob("modstudio.sqlite.moved-*"))
    assert len(list((folder / dbplace.BACKUPS).glob("modstudio-*.sqlite"))) == 1  # copy made at the move
    assert dbplace.reconcile(volume, folder, volume) is None  # same choice again: nothing to do

    _mkdb(volume / dbplace.DB, "v2")  # work done while on the volume
    assert "数据文件夹" in dbplace.reconcile(folder, folder, volume)  # back to the default
    assert _val(folder / dbplace.DB) == "v2"  # the newest data came home, not the old moved copy
    assert not (volume / dbplace.DB).exists()

    _mkdb(folder / dbplace.DB, "v3")
    dbplace.reconcile(volume, folder, volume)
    assert _val(volume / dbplace.DB) == "v3"


def test_lost_volume_is_restored_from_the_newest_backup(tmp_path):
    folder, volume = tmp_path / "data" / "db", tmp_path / "volume"
    volume.mkdir()
    _mkdb(folder / dbplace.DB, "v1")
    dbplace.reconcile(volume, folder, volume)
    _mkdb(volume / dbplace.DB, "v2")
    dbplace.backup_now(volume / dbplace.DB, folder, "test", keep=10)
    for p in volume.iterdir():
        p.unlink()  # docker compose down -v
    msg = dbplace.reconcile(volume, folder, volume)
    assert "恢复" in msg and _val(volume / dbplace.DB) == "v2"


def test_backup_rule_four_small_or_one_big(tmp_path):
    assert dbplace.classify("create", None) == "big"
    assert dbplace.classify("develop", {"changes": {"files": 10, "insertions": 1, "deletions": 0}}) == "big"
    assert dbplace.classify("develop", {"changes": {"files": 2, "insertions": 250, "deletions": 50}}) == "big"
    assert dbplace.classify("repair", {"changes": {"files": 9, "insertions": 200, "deletions": 99}}) == "small"
    assert dbplace.classify("develop", {}) == "small"
    folder, dbfile = tmp_path / "data" / "db", tmp_path / "volume" / dbplace.DB
    dbfile.parent.mkdir(parents=True)
    c = sqlite3.connect(dbfile)
    c.execute("CREATE TABLE tasks (kind TEXT, result_json TEXT, state TEXT, finished_at REAL)")
    c.commit()

    def finish(kind, changes=None):
        c.execute("INSERT INTO tasks VALUES (?, ?, 'succeeded', ?)", (kind, json.dumps({"changes": changes}), time.time()))
        c.commit()

    for _ in range(3):
        finish("develop", {"files": 1, "insertions": 5, "deletions": 0})
        assert dbplace.backup_if_due(dbfile, folder, keep=2) is None
    finish("repair")
    first = dbplace.backup_if_due(dbfile, folder, keep=2)
    assert first and "4 次微调" in json.loads((folder / dbplace.BACKUPS / "state.json").read_text(encoding="utf-8"))["reason"]
    assert dbplace.backup_if_due(dbfile, folder, keep=2) is None  # counter restarts after a backup
    finish("develop", {"files": 12, "insertions": 30, "deletions": 0})
    assert dbplace.backup_if_due(dbfile, folder, keep=2)  # one big task is enough
    finish("create")
    assert dbplace.backup_if_due(dbfile, folder, keep=2)
    assert len(list((folder / dbplace.BACKUPS).glob("modstudio-*.sqlite"))) == 2  # keep the newest N
    st = dbplace.status(dbfile, folder, True)
    assert st["location"] == "volume" and st["pending"] == {"small": 0, "big": 0}
    c.close()


def test_one_connection_per_thread_and_reconfigure(tmp_path):
    db.configure(tmp_path / "a.sqlite")
    db.query("CREATE TABLE IF NOT EXISTS t (v INTEGER)")
    first = db._thread_conn()
    assert db._thread_conn() is first
    seen = []
    th = threading.Thread(target=lambda: seen.append(db._thread_conn()))
    th.start()
    th.join()
    assert seen[0] is not first  # sqlite connections are never shared across threads
    with db.tx() as c:
        c.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(RuntimeError):
            with db.tx():
                pass
    with pytest.raises(ZeroDivisionError):
        with db.tx() as c:
            c.execute("INSERT INTO t VALUES (2)")
            1 / 0
    assert [r[0] for r in db.query("SELECT v FROM t")] == [1]  # rolled back, connection still usable
    db.configure(tmp_path / "b.sqlite")
    assert db._thread_conn() is not first


def test_change_stats_counts_the_task_diff(tmp_path):
    import subprocess
    from runner.task import change_stats
    ws = tmp_path / "ws"
    ws.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(ws), "-c", "user.email=t@t", "-c", "user.name=t", *a], check=True, capture_output=True, text=True).stdout.strip()
    g("init", "-q")
    (ws / "a.txt").write_text("1\n2\n3\n")
    g("add", "-A"); g("commit", "-qm", "a")
    before = g("rev-parse", "HEAD")
    (ws / "a.txt").write_text("1\nX\n3\n")
    (ws / "b.bin").write_bytes(b"\0\1\2")
    g("add", "-A"); g("commit", "-qm", "b")
    assert change_stats(ws, before, g("rev-parse", "HEAD")) == {"files": 2, "insertions": 1, "deletions": 1}
    assert change_stats(ws, None, before) is None
