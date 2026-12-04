"""Projects: creation (locked profile), listing, details, chat history."""
from __future__ import annotations

import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from msshared.effort import DEFAULT_EFFORT, EFFORTS, LABELS as EFFORT_LABELS
from msshared.ids import default_package, validate_mod_id, validate_package, validate_version
from msshared.profiles import STATUS_LABELS, load_planned, public_view
from . import db
from .auth import User, current_user

router = APIRouter(prefix="/api")


def get_project(pid: str, user: User) -> dict:
    """Ownership check for every project-scoped endpoint (admins may read all)."""
    row = db.one("SELECT * FROM projects WHERE id=? AND deleted=0", (pid,))
    if not row or (row["owner_id"] != user.id and not user.is_admin):
        raise HTTPException(404, "项目不存在")
    return dict(row)


def project_view(p: dict) -> dict:
    out = {k: p[k] for k in ("id", "name", "mod_id", "package", "mod_version", "description", "profile_id", "minecraft",
                             "loader", "loader_version", "created_at", "updated_at", "latest_build_id", "latest_verified_build_id")}
    out["effort"] = p.get("effort") or DEFAULT_EFFORT
    out["has_session"] = bool(p.get("claude_session_id"))
    return out


@router.get("/profiles")
def list_profiles(request: Request, user: User = Depends(current_user)):
    st = request.app.state
    return {
        "profiles": [public_view(p, st.settings.allow_experimental) for p in st.profiles.values()],
        "planned": [{**x, "status": "unavailable", "status_label": STATUS_LABELS["unavailable"], "selectable": False}
                    for x in load_planned(st.settings.profiles_dir)],
    }


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    mod_id: str = Field(min_length=2, max_length=64)
    package: str | None = Field(default=None, max_length=128)
    mod_version: str = Field(default="0.1.0", max_length=32)
    description: str = Field(default="", max_length=300)
    profile_id: str = Field(max_length=64)
    requirements: str = Field(min_length=1, max_length=20000)
    client_request_id: str = Field(min_length=8, max_length=64)
    effort: str = Field(default=DEFAULT_EFFORT, max_length=16)


class SettingsIn(BaseModel):
    effort: str = Field(max_length=16)


def check_effort(value: str) -> str:
    if value not in EFFORTS:
        raise HTTPException(400, f"思考强度只能是 {', '.join(EFFORTS)}")
    return value


@router.get("/efforts")
def list_efforts(user: User = Depends(current_user)):
    return {"levels": [{"id": e, "label": EFFORT_LABELS[e]} for e in EFFORTS], "default": DEFAULT_EFFORT}


@router.post("/projects/{pid}/settings")
def update_settings(pid: str, body: SettingsIn, user: User = Depends(current_user)):
    """Project settings the owner may change at any time; applies from the next Claude run."""
    get_project(pid, user)
    effort = check_effort(body.effort)
    with db.tx() as c:
        c.execute("UPDATE projects SET effort=?, updated_at=? WHERE id=?", (effort, time.time(), pid))
    return {"effort": effort}


@router.post("/projects")
def create_project(body: ProjectIn, request: Request, user: User = Depends(current_user)):
    st = request.app.state
    profile = st.profiles.get(body.profile_id)
    if not profile:
        raise HTTPException(400, "未知的版本组合；请从列表中选择")
    view = public_view(profile, st.settings.allow_experimental)
    if not view["selectable"]:
        raise HTTPException(400, f"该版本组合当前不可选（{view['status_label']}）")
    try:
        mod_id = validate_mod_id(body.mod_id.strip())
        package = validate_package((body.package or default_package(mod_id)).strip())
        version = validate_version(body.mod_version.strip())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    name = " ".join(body.name.split())
    effort = check_effort(body.effort)
    from .tasks import submit_task  # local import: tasks depends on projects
    # Idempotent creation: the same client_request_id returns the same project and create task.
    existing = db.one("SELECT id FROM projects WHERE owner_id=? AND create_request_id=?", (user.id, body.client_request_id))
    if existing:
        t = db.one("SELECT id FROM tasks WHERE project_id=? AND kind='create' ORDER BY created_at LIMIT 1", (existing["id"],))
        if t is None:  # project row committed but task insert was interrupted: finish the job
            t = submit_task(request, user, existing["id"], "create", body.requirements, body.client_request_id, [])
        return {"project_id": existing["id"], "task_id": t["id"], "duplicate": True}
    limit = user.max_projects or st.settings.max_projects_per_user
    pid = secrets.token_hex(16)
    now = time.time()
    with db.tx() as c:
        n = c.execute("SELECT COUNT(*) FROM projects WHERE owner_id=? AND deleted=0", (user.id,)).fetchone()[0]
        if n >= limit:
            raise HTTPException(409, f"已达到项目数量上限 {limit}")
        if c.execute("SELECT 1 FROM projects WHERE owner_id=? AND mod_id=?", (user.id, mod_id)).fetchone():
            raise HTTPException(409, f"你已有 Mod ID 为 {mod_id} 的项目")
        c.execute("INSERT INTO projects(id, owner_id, name, mod_id, package, mod_version, description, profile_id, minecraft, loader, "
                  "loader_version, created_at, updated_at, create_request_id, effort) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (pid, user.id, name, mod_id, package, version, body.description.strip(), profile["id"], profile["minecraft"],
                   profile["loader"], profile["loader_version"], now, now, body.client_request_id, effort))
    st.layout.ensure_project(pid)
    task = submit_task(request, user, pid, "create", body.requirements, body.client_request_id, [])
    return {"project_id": pid, "task_id": task["id"], "duplicate": False}


@router.get("/projects")
def list_projects(user: User = Depends(current_user)):
    rows = db.query("SELECT p.*, (SELECT state FROM tasks t WHERE t.project_id=p.id ORDER BY created_at DESC LIMIT 1) last_state, "
                    "(SELECT COALESCE(SUM(cost_usd), 0) FROM usage_records u WHERE u.project_id=p.id) cost_usd "
                    "FROM projects p WHERE p.owner_id=? AND p.deleted=0 ORDER BY p.updated_at DESC", (user.id,))
    return [{**project_view(dict(r)), "last_state": r["last_state"], "cost_usd": round(r["cost_usd"], 6)} for r in rows]


@router.get("/projects/{pid}")
def project_detail(pid: str, request: Request, user: User = Depends(current_user)):
    p = get_project(pid, user)
    profile = request.app.state.profiles.get(p["profile_id"])
    active = db.one(f"SELECT id, state FROM tasks WHERE project_id=? AND state IN ({','.join('?' * len(db.ACTIVE_STATES))})",
                    (pid, *db.ACTIVE_STATES))
    sessions = db.query("SELECT session_id, origin, parent_session_id, task_id, transcript_persisted, created_at FROM claude_sessions "
                        "WHERE project_id=? ORDER BY id", (pid,))
    return {
        "project": project_view(p),
        "profile": public_view(profile, True) if profile else None,
        "active_task": dict(active) if active else None,
        "sessions": [dict(s) for s in sessions],
        "cost_usd": round(db.one("SELECT COALESCE(SUM(cost_usd), 0) c FROM usage_records WHERE project_id=?", (pid,))["c"], 6),
    }


@router.get("/projects/{pid}/messages")
def project_messages(pid: str, after: int = 0, user: User = Depends(current_user)):
    get_project(pid, user)
    rows = db.query("SELECT id, task_id, role, content, meta, created_at FROM messages WHERE project_id=? AND id>? ORDER BY id LIMIT 500",
                    (pid, after))
    return [{**dict(r), "meta": db.jloads(r["meta"], {})} for r in rows]


@router.get("/projects/{pid}/tasks")
def project_tasks(pid: str, user: User = Depends(current_user)):
    get_project(pid, user)
    rows = db.query("SELECT id, kind, prompt, state, phase_detail, exit_reason, attempt, created_at, started_at, finished_at, result_json "
                    "FROM tasks WHERE project_id=? ORDER BY created_at DESC LIMIT 100", (pid,))
    out = []
    for r in rows:
        d = dict(r)
        res = db.jloads(d.pop("result_json"), {}) or {}
        d["prompt"] = d["prompt"][:300]
        d["source"] = {"pre_task_commit": res.get("pre_task_commit"), "final_commit": res.get("final_commit")}
        d["result_status"] = res.get("status")
        out.append(d)
    return out
