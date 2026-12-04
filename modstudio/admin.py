"""Health (web / scheduler / dependency configuration) and admin actions."""
from __future__ import annotations

import os
import shutil
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from . import db, dbplace
from .auth import User, require_admin
from .config import provider_from_env
from .ingest import Ingestor
from .provider_check import run_check

router = APIRouter()


@router.get("/api/health")
def health():
    """Liveness only; never calls the model provider."""
    db.one("SELECT 1")
    return {"web": "ok"}


def supervisor_status(settings) -> list[dict]:
    now = time.time()
    out = []
    for r in db.query("SELECT * FROM supervisors ORDER BY last_seen DESC"):
        info = db.jloads(r["info"], {})
        prog = info.get("progress") if isinstance(info.get("progress"), dict) else {}
        tick_at = prog.get("tick_at") if isinstance(prog.get("tick_at"), (int, float)) else None
        online = now - r["last_seen"] < settings.supervisor_lost_after_s
        # Heartbeat = the process is alive; tick_at = it completed a whole scheduling loop (events, finalize,
        # claims). A heartbeat with an old tick_at means the loop is stuck. Older supervisors report no tick_at.
        out.append({"id": r["id"], "last_seen": r["last_seen"], "age_s": round(now - r["last_seen"], 1), "online": online,
                    "loop_age_s": round(r["last_seen"] - tick_at, 1) if tick_at else None,
                    "progressing": None if tick_at is None else online and r["last_seen"] - tick_at < 60,
                    "docker_ok": prog.get("docker_ok"), "info": info})
    return out


@router.get("/api/admin/health")
def admin_health(request: Request, admin: User = Depends(require_admin)):
    st = request.app.state
    s = st.settings
    now = time.time()
    du = shutil.disk_usage(s.data_dir)
    sups = supervisor_status(s)
    stale = db.query(f"SELECT id, project_id, state, supervisor_id, heartbeat_at FROM tasks WHERE state IN ({','.join('?' * len(db.RUNNING_STATES))}) "
                     f"AND (heartbeat_at IS NULL OR heartbeat_at < ?)", (*db.RUNNING_STATES, now - s.supervisor_lost_after_s))
    counts = {r["state"]: r["n"] for r in db.query("SELECT state, COUNT(*) n FROM tasks GROUP BY state")}
    pc = provider_from_env()
    image_enabled = os.environ.get("IMAGE_API_ENABLED", "").lower() in ("1", "true", "yes")
    seed = next((x["info"].get("seed_manifest") for x in sups if x["info"].get("seed_manifest")), None)
    mcp_servers = [{"server": name, "package": m.get("package"), "version": m.get("version"), "serverInfo": m.get("serverInfo"),
                    "tools": [t.get("name") for t in m.get("tools", [])], "game_test": m.get("game_test"),
                    "claude_mcp_list_connected": m.get("claude_mcp_list_connected")}
                   for name, m in ((seed or {}).get("mcp") or {}).items()]
    return {
        "web": {"ok": True, "data_dir": str(s.data_dir), "disk_free_gb": round(du.free / 1e9, 1), "disk_total_gb": round(du.total / 1e9, 1),
                "db_migrations": [r[0] for r in db.query("SELECT version FROM schema_migrations")],
                "database": dbplace.status(s.db_path, s.data_dir / "db", dbplace.on_volume(s))},
        "scheduler": {"supervisors": sups, "online": any(x["online"] for x in sups), "task_counts": counts,
                      "stale_tasks": [dict(r) for r in stale], "max_concurrency": s.max_concurrency},
        "dependencies": {
            "provider": pc.masked(),
            "profiles": {pid: p["status"] for pid, p in st.profiles.items()},
            "claude_code": (seed or {}).get("claude_code_version"),
            "mcp": mcp_servers or None,
            "game_test_server": next((m["server"] for m in mcp_servers if (m["game_test"] or {}).get("available")), None),
            "skills": (seed or {}).get("skills"),
            "image_provider": {"enabled": image_enabled, "protocol": os.environ.get("IMAGE_API_PROTOCOL", "openai_images") if image_enabled else None,
                               "verified": False, "note": "OpenAI 兼容 images/generations 协议已实现，未经真实服务验证；ComfyUI 未实现"},
        },
        "limits": s.limits() | {"upload_max_bytes": s.upload_max_bytes, "project_disk_quota_mb": s.project_disk_quota_mb,
                                "max_projects_per_user": s.max_projects_per_user, "container_cpus": s.container_cpus,
                                "container_memory": s.container_memory, "container_pids": s.container_pids},
    }


class ProviderCheckIn(BaseModel):
    include_image: bool = True


@router.post("/api/admin/provider-check")
async def provider_check(body: ProviderCheckIn, request: Request, admin: User = Depends(require_admin)):
    result = await run_in_threadpool(run_check, None, body.include_image)
    request.app.state.last_provider_check = result
    return result


@router.get("/api/admin/provider-check")
def last_provider_check(request: Request, admin: User = Depends(require_admin)):
    return getattr(request.app.state, "last_provider_check", None) or {"note": "尚未执行"}


@router.post("/api/admin/tasks/{tid}/mark-interrupted")
def mark_interrupted(tid: str, request: Request, admin: User = Depends(require_admin)):
    """For a task whose supervisor is gone for good: the admin confirms the container no longer exists."""
    t = db.one("SELECT state, heartbeat_at FROM tasks WHERE id=?", (tid,))
    if not t:
        raise HTTPException(404, "任务不存在")
    if t["state"] in db.TERMINAL_STATES:
        return {"state": t["state"]}
    if t["heartbeat_at"] and time.time() - t["heartbeat_at"] < request.app.state.settings.supervisor_lost_after_s:
        raise HTTPException(409, "调度器仍在报告该任务的心跳，请先取消任务")
    return {"state": Ingestor(request.app.state).finalize(tid, None, "admin_marked_interrupted")}


@router.get("/api/admin/tasks")
def admin_tasks(admin: User = Depends(require_admin)):
    rows = db.query("SELECT t.id, t.project_id, p.name project, u.username, t.kind, t.state, t.created_at, t.started_at, t.finished_at, "
                    "t.supervisor_id, t.container_name, t.heartbeat_at, t.exit_reason FROM tasks t JOIN projects p ON p.id=t.project_id "
                    "JOIN users u ON u.id=t.user_id ORDER BY t.created_at DESC LIMIT 200")
    return [dict(r) for r in rows]
