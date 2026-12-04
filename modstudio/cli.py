"""Admin CLI (run inside the web container: `docker compose exec web python -m modstudio.cli ...`).

  create-user NAME [--admin] [--max-projects N]   password from TTY, or stdin with --password-stdin
  set-password NAME [--password-stdin]            reset a password (revokes that user's sessions)
  migrate                                         apply database migrations
  check-config                                    validate .env / provider settings (no network)
  backup --dest DIR                               consistent SQLite snapshot + project data archive
  restore ARCHIVE --data-dir DIR                  restore into an EMPTY data dir
  disk-report                                     per-project disk usage vs quota
  delete-project PID [--purge]                    hide a project; --purge removes only its own directories
  prune --task-days N                             delete finished tasks' scratch outputs older than N days
  backfill-usage [--dry-run]                      cost of tasks run before billing existed, from saved session transcripts
  reprice-usage [--dry-run]                       correct a wrong price: recompute every usage record at the current prices
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import time
from pathlib import Path

from . import db, dbplace
from .auth import create_user, hash_password, validate_new_password
from .config import load_settings, provider_from_env
from msshared.usage import cost as _usage_cost
from .paths import dir_size

BACKUP_EXCLUDE = ("/gradle/", "/mcp-cache/", "/home/.cache/", "/home/.npm-global/", "/workspace/build/", "/workspace/.gradle/", "/workspace/run/")


def read_password(from_stdin: bool) -> str | None:
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")  # files written on Windows end lines with CRLF
    pw = getpass.getpass("新密码: ")
    if getpass.getpass("再次输入: ") != pw:
        print("两次输入不一致", file=sys.stderr)
        return None
    return pw


def cmd_create_user(a, s) -> int:
    pw = read_password(a.password_stdin)
    if pw is None:
        return 1
    uid = create_user(a.username, pw, a.admin, a.max_projects)
    print(f"created user {a.username} id={uid} admin={a.admin}")
    return 0


def cmd_set_password(a, s) -> int:
    pw = read_password(a.password_stdin)
    if pw is None:
        return 1
    validate_new_password(pw)
    with db.tx() as c:
        cur = c.execute("UPDATE users SET password_hash=? WHERE username=?", (hash_password(pw), a.username))
        if not cur.rowcount:
            raise ValueError("用户不存在")
        c.execute("DELETE FROM sessions WHERE user_id=(SELECT id FROM users WHERE username=?)", (a.username,))
    print(f"password updated for {a.username}; existing sessions revoked")
    return 0


def cmd_check_config(a, s) -> int:
    pc = provider_from_env()
    print(json.dumps({"provider": pc.masked(), "data_dir": str(s.data_dir), "limits": s.limits()}, ensure_ascii=False, indent=2))
    return 1 if pc.errors else 0


def cmd_backup(a, s) -> int:
    dest = Path(a.dest)
    dest.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    snap = dest / f"modstudio-db-{stamp}.sqlite"
    src = sqlite3.connect(s.db_path)
    out = sqlite3.connect(snap)
    with out:
        src.backup(out)  # online, consistent snapshot while the web keeps running
    src.close()
    out.close()
    archive = dest / f"modstudio-data-{stamp}.tar.gz"

    def filt(ti: tarfile.TarInfo):
        p = "/" + ti.name.replace("\\", "/") + ("/" if ti.isdir() else "")
        if any(x in p for x in BACKUP_EXCLUDE) or ti.issym() or ti.islnk() or ti.isdev():
            return None
        return ti

    with tarfile.open(archive, "w:gz") as tf:
        tf.add(snap, arcname="db/modstudio.sqlite")
        for sub in ("projects", "artifacts", "tasks"):
            if (s.data_dir / sub).exists():
                tf.add(s.data_dir / sub, arcname=sub, filter=filt)
    snap.unlink()
    print(f"backup written: {archive} ({archive.stat().st_size // (1024 * 1024)} MB)")
    print("包含：数据库、源码与 Git、Claude 会话与配置、上传日志、任务事件/构建输出、发布的 JAR 与测试证据。不含：Gradle/MCP 缓存（可重新下载）。")
    return 0


def cmd_restore(a, s) -> int:
    target = Path(a.data_dir).resolve()
    if target.exists() and any(target.iterdir()):
        print(f"拒绝恢复：{target} 不是空目录", file=sys.stderr)
        return 1
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(a.archive, "r:gz") as tf:
        tf.extractall(target, filter="data")  # rejects absolute paths, '..', links outside, devices
    print(f"restored into {target}; 用新的 MODSTUDIO_DATA_DIR 启动后运行 migrate")
    return 0


def cmd_disk_report(a, s) -> int:
    rows = db.query("SELECT p.id, p.name, u.username FROM projects p JOIN users u ON u.id=p.owner_id WHERE p.deleted=0")
    for r in rows:
        base = s.data_dir / "projects" / r["id"]
        sizes = {sub: dir_size(base / sub) // (1024 * 1024) for sub in ("workspace", "claude", "gradle", "mcp-cache", "home", "uploads")}
        art = dir_size(s.data_dir / "artifacts" / r["id"]) // (1024 * 1024)
        total = sum(sizes.values()) + art
        flag = " OVER QUOTA" if total > s.project_disk_quota_mb else ""
        print(f"{r['id']} {r['username']}/{r['name']}: {total} MB {sizes} artifacts={art}MB{flag}")
    return 0


def _transcript_messages(claude_dir: Path) -> list[tuple[float, dict]]:
    """(timestamp, final usage + model) of every API message in a project's session transcripts, once per id."""
    from datetime import datetime
    from msshared.usage import TOKENS, _n
    seen, out = set(), []
    for f in sorted(claude_dir.rglob("*.jsonl")) if claude_dir.is_dir() else []:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            m = e.get("message") if isinstance(e, dict) and e.get("type") == "assistant" else None
            if not isinstance(m, dict) or not isinstance(m.get("usage"), dict) or not m.get("id") or m["id"] in seen:
                continue
            try:
                ts = datetime.fromisoformat(str(e.get("timestamp")).replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            seen.add(m["id"])
            out.append((ts, {**{k: _n(m["usage"].get(k)) for k in TOKENS}, "model": str(m.get("model") or "unknown")[:100]}))
    return out


def cmd_backfill_usage(a, s) -> int:
    """Bill tasks that ran before usage was recorded: each API message in the project's saved Claude sessions goes
    to the task whose run window (started..finished) contains it. Tasks that already have records are left alone."""
    from msshared.usage import TOKENS, cost
    from .billing import record
    prices = s.prices()
    grand = 0.0
    for p in db.query("SELECT id, name FROM projects"):
        tasks = [dict(t) for t in db.query("SELECT id, project_id, user_id, started_at, finished_at FROM tasks WHERE project_id=? "
                                           "AND started_at IS NOT NULL ORDER BY started_at", (p["id"],))]
        billed = {r["task_id"] for r in db.query("SELECT DISTINCT task_id FROM usage_records WHERE project_id=?", (p["id"],))}
        per_task: dict[str, dict] = {}
        for ts, u in _transcript_messages(s.data_dir / "projects" / p["id"] / "claude"):
            t = next((t for t in tasks if t["started_at"] - 60 <= ts <= (t["finished_at"] or time.time()) + 60), None)
            if t is None or t["id"] in billed:
                continue
            agg = per_task.setdefault(t["id"], {**{k: 0 for k in TOKENS}, "models": {}, "source": "backfill", "task": t, "messages": 0})
            agg["messages"] += 1
            mm = agg["models"].setdefault(u["model"], {k: 0 for k in TOKENS})
            for k in TOKENS:
                agg[k] += u[k]
                mm[k] += u[k]
        for tid, agg in per_task.items():
            t = agg.pop("task")
            n = agg.pop("messages")
            usd = cost(agg, prices)
            grand += usd
            print(f"{p['name']} 任务 {tid[:8]}：{n} 条 API 消息，输入 {agg['input_tokens'] + agg['cache_creation_input_tokens'] + agg['cache_read_input_tokens']:,}，"
                  f"输出 {agg['output_tokens']:,}，${usd:.4f}")
            if not a.dry_run:
                with db.tx() as c:
                    record(c, t, f"backfill:{tid}", {"purpose": "backfill", "usage": agg}, prices, created_at=t["finished_at"] or t["started_at"])
    print(f"合计 ${grand:.4f}{'（仅预览，未写入）' if a.dry_run else ''}")
    return 0


def cmd_reprice_usage(a, s) -> int:
    """Recompute all usage records at the current .env prices (a correction, so it does rewrite history)."""
    prices = s.prices()
    rows = db.query("SELECT id, input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens, cost_usd FROM usage_records")
    old = sum(r["cost_usd"] for r in rows)
    new_costs = []
    for r in rows:
        u = {"input_tokens": r["input_tokens"], "output_tokens": r["output_tokens"],
             "cache_creation_input_tokens": r["cache_creation_tokens"], "cache_read_input_tokens": r["cache_read_tokens"]}
        new_costs.append((r["id"], _usage_cost(u, prices)))
    new = sum(c for _, c in new_costs)
    print(f"{len(rows)} 条记录；单价 {prices}；合计 ${old:.4f} → ${new:.4f}{'（仅预览，未写入）' if a.dry_run else ''}")
    if not a.dry_run:
        with db.tx() as c:
            for rid, cost in new_costs:
                c.execute("UPDATE usage_records SET cost_usd=?, price_input=?, price_output=?, price_cache_write=?, price_cache_read=? WHERE id=?",
                          (cost, prices["input"], prices["output"], prices["cache_write"], prices["cache_read"], rid))
    return 0


def cmd_delete_project(a, s) -> int:
    """Soft-delete a project (hidden, downloads disabled); --purge also removes only its own data dirs."""
    from msshared.ids import HEX_ID_RE
    pid = a.project_id
    if not HEX_ID_RE.match(pid):
        raise ValueError("项目 ID 必须是 32 位十六进制")
    row = db.one("SELECT id, name FROM projects WHERE id=?", (pid,))
    if not row:
        raise ValueError("项目不存在")
    active = db.one(f"SELECT id FROM tasks WHERE project_id=? AND state IN ({','.join('?' * len(db.ACTIVE_STATES))})", (pid, *db.ACTIVE_STATES))
    if active:
        raise ValueError(f"项目有未结束的任务 {active['id']}，请先取消")
    with db.tx() as c:
        c.execute("UPDATE projects SET deleted=1, updated_at=? WHERE id=?", (time.time(), pid))
    print(f"project {pid} ({row['name']}) marked deleted")
    if a.purge:
        tids = [r["id"] for r in db.query("SELECT id FROM tasks WHERE project_id=?", (pid,))]
        targets = [s.data_dir / "projects" / pid, s.data_dir / "artifacts" / pid] + [s.data_dir / "tasks" / t for t in tids if HEX_ID_RE.match(t)]
        for t in targets:
            if t.exists() and s.data_dir.resolve() in t.resolve().parents and not t.is_symlink():
                shutil.rmtree(t)
                print("removed", t)
        print(f"如启用了 MODSTUDIO_CACHE_VOLUMES，请在宿主机执行：docker volume rm ms-gradle-{pid} ms-mcp-{pid}")
    return 0


def cmd_prune(a, s) -> int:
    cutoff = time.time() - a.task_days * 86400
    rows = db.query(f"SELECT id FROM tasks WHERE state IN ({','.join('?' * len(db.TERMINAL_STATES))}) AND finished_at < ?", (*db.TERMINAL_STATES, cutoff))
    freed = 0
    for r in rows:
        out = s.data_dir / "tasks" / r["id"] / "out"
        for sub in ("builds", "mcp"):
            d = out / sub
            if d.exists():
                freed += dir_size(d)
                shutil.rmtree(d)
    print(f"pruned scratch outputs of {len(rows)} tasks, freed {freed // (1024 * 1024)} MB (events, results and published artifacts kept)")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="modstudio.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-user")
    c.add_argument("username")
    c.add_argument("--admin", action="store_true")
    c.add_argument("--max-projects", type=int)
    c.add_argument("--password-stdin", action="store_true")
    sp = sub.add_parser("set-password")
    sp.add_argument("username")
    sp.add_argument("--password-stdin", action="store_true")
    sub.add_parser("migrate")
    sub.add_parser("check-config")
    b = sub.add_parser("backup")
    b.add_argument("--dest", default=os.environ.get("MODSTUDIO_BACKUP_DIR", "/backups"))
    r = sub.add_parser("restore")
    r.add_argument("archive")
    r.add_argument("--data-dir", required=True)
    sub.add_parser("disk-report")
    dp = sub.add_parser("delete-project")
    dp.add_argument("project_id")
    dp.add_argument("--purge", action="store_true", help="also delete this project's files (source, sessions, caches, artifacts)")
    p = sub.add_parser("prune")
    p.add_argument("--task-days", type=int, default=30)
    bu = sub.add_parser("backfill-usage")
    bu.add_argument("--dry-run", action="store_true")
    rp = sub.add_parser("reprice-usage")
    rp.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    s = load_settings()
    if a.cmd != "restore":
        moved = dbplace.startup(s)
        if moved:
            print(moved)
        db.configure(s.db_path)
        db.migrate()
    handler = {"create-user": cmd_create_user, "set-password": cmd_set_password, "migrate": lambda a, s: print("migrations applied") or 0, "check-config": cmd_check_config,
               "backup": cmd_backup, "restore": cmd_restore, "delete-project": cmd_delete_project, "disk-report": cmd_disk_report, "prune": cmd_prune,
               "backfill-usage": cmd_backfill_usage, "reprice-usage": cmd_reprice_usage}[a.cmd]
    try:
        return handler(a, s)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
