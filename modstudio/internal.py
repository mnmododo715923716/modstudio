"""Internal API used only by the host runner_supervisor (Bearer MODSTUDIO_SUPERVISOR_TOKEN).

The supervisor polls: claim → (start container) → started → events* → finished.
Only structured IDs flow here; images, mounts and limits are decided by the
supervisor's own trusted configuration, never by request data.
"""
from __future__ import annotations

import hmac
import json
import shutil
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from msshared.ids import HEX_ID_RE
from . import db
from .ingest import Ingestor

router = APIRouter(prefix="/internal")


def require_supervisor(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    token = request.app.state.settings.supervisor_token
    if not auth.startswith("Bearer ") or not hmac.compare_digest(auth[7:], token):
        raise HTTPException(401, "invalid supervisor token")
    return "ok"


class Heartbeat(BaseModel):
    supervisor_id: str = Field(max_length=64)
    info: dict = Field(default_factory=dict)
    containers: list[dict] = Field(default_factory=list)


@router.post("/supervisor/heartbeat")
def heartbeat(body: Heartbeat, request: Request, _=Depends(require_supervisor)):
    now = time.time()
    running_ids = [c.get("task_id") for c in body.containers if HEX_ID_RE.match(str(c.get("task_id", "")))]
    with db.tx() as c:
        c.execute("INSERT INTO supervisors(id, last_seen, info) VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET last_seen=excluded.last_seen, info=excluded.info",
                  (body.supervisor_id, now, db.jdumps(body.info)))
        for tid in running_ids:
            c.execute("UPDATE tasks SET heartbeat_at=? WHERE id=? AND supervisor_id=?", (now, tid, body.supervisor_id))
    rows = db.query(f"SELECT id, state, cancel_requested, event_cursor, deadline, container_name FROM tasks WHERE supervisor_id=? "
                    f"AND state IN ({','.join('?' * len(db.RUNNING_STATES))})", (body.supervisor_id, *db.RUNNING_STATES))
    return {"tasks": [dict(r) for r in rows], "server_time": now}


class Claim(BaseModel):
    supervisor_id: str = Field(max_length=64)


@router.post("/supervisor/claim")
def claim(body: Claim, request: Request, _=Depends(require_supervisor)):
    st = request.app.state
    now = time.time()
    with db.tx() as c:
        active = c.execute(f"SELECT COUNT(*) FROM tasks WHERE state IN ({','.join('?' * len(db.RUNNING_STATES))})", db.RUNNING_STATES).fetchone()[0]
        if active >= st.settings.max_concurrency:
            return {"task": None, "reason": "concurrency"}
        row = c.execute("SELECT t.* FROM tasks t JOIN projects p ON p.id=t.project_id JOIN users u ON u.id=p.owner_id "
                        "WHERE t.state='queued' AND p.deleted=0 AND u.disabled=0 ORDER BY t.created_at LIMIT 1").fetchone()
        if not row:
            return {"task": None}
        deadline = now + st.settings.task_timeout_s
        c.execute("UPDATE tasks SET state='dispatched', supervisor_id=?, attempt=attempt+1, started_at=COALESCE(started_at, ?), "
                  "heartbeat_at=?, deadline=?, updated_at=? WHERE id=? AND state='queued'",
                  (body.supervisor_id, now, now, deadline, now, row["id"]))
        task = dict(row)
        project = dict(c.execute("SELECT * FROM projects WHERE id=?", (task["project_id"],)).fetchone())
        owner = c.execute("SELECT username FROM users WHERE id=?", (project["owner_id"],)).fetchone()["username"]
        uploads = [dict(u) for u in c.execute(
            f"SELECT * FROM uploads WHERE project_id=? AND id IN ({','.join('?' * len(json.loads(task['upload_ids'])))})",
            (task["project_id"], *json.loads(task["upload_ids"])))] if json.loads(task["upload_ids"]) else []
    try:
        write_task_input(st, task, project, owner, uploads, deadline)
    except Exception as exc:
        Ingestor(st).finalize(task["id"], None, f"task_input_error: {exc}")
        raise HTTPException(500, "failed to prepare task input")
    return {"task": {"task_id": task["id"], "project_id": task["project_id"], "profile_id": project["profile_id"],
                     "deadline": deadline, "attempt": task["attempt"] + 1}}


def write_task_input(st, task: dict, project: dict, owner: str, uploads: list[dict], deadline: float) -> None:
    lay = st.layout
    lay.ensure_project(project["id"])
    lay.ensure_task(task["id"])
    for u in uploads:
        src = lay.project_dir(project["id"], "uploads") / u["stored_name"]
        shutil.copyfile(src, lay.task_in(task["id"]) / "uploads" / u["stored_name"])
    spec = {
        "task_id": task["id"], "project_id": project["id"], "kind": task["kind"], "prompt": task["prompt"],
        "profile_id": project["profile_id"],
        "mod": {"mod_id": project["mod_id"], "package": project["package"], "name": project["name"], "version": project["mod_version"],
                "description": project["description"], "authors": owner},
        "session": {"session_id": project["claude_session_id"]},
        "effort": project["effort"],  # read when the task is dispatched: a change applies to the next task
        "uploads": [{"stored_name": u["stored_name"], "display_name": u["display_name"], "size": u["size"], "encoding": u["encoding"], "kind": u["kind"]} for u in uploads],
        "limits": st.settings.limits(),
        "deadline": deadline,
    }
    (lay.task_in(task["id"]) / "task.json").write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")


class Started(BaseModel):
    container_id: str = Field(max_length=128)
    container_name: str = Field(max_length=128)
    run_id: str | None = Field(default=None, max_length=64)


@router.post("/tasks/{tid}/started")
def started(tid: str, body: Started, _=Depends(require_supervisor)):
    """Idempotent: the supervisor repeats it until it gets a reply. A task that already ended stays ended
    and the reply tells the supervisor so (it then stops the container)."""
    now = time.time()
    with db.tx() as c:
        c.execute(f"UPDATE tasks SET state=CASE WHEN state='dispatched' THEN 'running' ELSE state END, container_id=?, container_name=?, "
                  f"heartbeat_at=?, updated_at=? WHERE id=? AND state NOT IN ({','.join('?' * len(db.TERMINAL_STATES))})",
                  (body.container_id, body.container_name, now, now, tid, *db.TERMINAL_STATES))
        row = c.execute("SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()
    if not row:
        raise HTTPException(404, "unknown task")
    return {"ok": True, "state": row["state"]}


MAX_START_ATTEMPTS = 3


class Release(BaseModel):
    supervisor_id: str = Field(max_length=64)
    reason: str = Field(default="container_start_failed", max_length=64)


@router.post("/tasks/{tid}/release")
def release(tid: str, body: Release, request: Request, _=Depends(require_supervisor)):
    """The supervisor could not start a container for a claimed task (Docker/host problem, not the task):
    put it back in the queue. Only a task still 'dispatched' to that supervisor without a container is
    released; anything else is left alone (idempotent). After MAX_START_ATTEMPTS claims it fails instead
    of cycling forever."""
    t = db.one("SELECT state, supervisor_id, container_id, attempt FROM tasks WHERE id=?", (tid,))
    if not t:
        raise HTTPException(404, "unknown task")
    if t["state"] != "dispatched" or t["supervisor_id"] != body.supervisor_id or t["container_id"]:
        return {"state": t["state"], "released": False}
    if int(t["attempt"] or 0) >= MAX_START_ATTEMPTS:
        state = Ingestor(request.app.state).finalize(tid, None, f"container_start_failed_x{t['attempt']}")
        return {"state": state, "released": False}
    with db.tx() as c:
        c.execute("UPDATE tasks SET state='queued', supervisor_id=NULL, deadline=NULL, heartbeat_at=NULL, updated_at=? "
                  "WHERE id=? AND state='dispatched' AND supervisor_id=? AND container_id IS NULL",
                  (time.time(), tid, body.supervisor_id))
    return {"state": "queued", "released": True}


class Events(BaseModel):
    events: list[dict] = Field(max_length=1000)


@router.post("/tasks/{tid}/events")
def events(tid: str, body: Events, request: Request, _=Depends(require_supervisor)):
    if not HEX_ID_RE.match(tid):
        raise HTTPException(400, "bad id")
    try:
        cursor = Ingestor(request.app.state).ingest(tid, [e for e in body.events if isinstance(e.get("seq"), int)])
    except KeyError:
        raise HTTPException(404, "unknown task")
    return {"cursor": cursor}


class Finished(BaseModel):
    exit_code: int | None = None
    reason: str = Field(default="exited", max_length=64)
    run_id: str | None = Field(default=None, max_length=64)


@router.post("/tasks/{tid}/finished")
def finished(tid: str, body: Finished, request: Request, _=Depends(require_supervisor)):
    state = Ingestor(request.app.state).finalize(tid, body.exit_code, body.reason, run_id=body.run_id)
    return {"state": state}


@router.get("/tasks/{tid}/control")
def control(tid: str, _=Depends(require_supervisor)):
    t = db.one("SELECT state, cancel_requested, deadline, event_cursor FROM tasks WHERE id=?", (tid,))
    if not t:
        raise HTTPException(404, "unknown task")
    return dict(t)
