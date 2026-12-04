"""Task submission, cancellation, details and SSE event streaming (DB-backed, replayable)."""
from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import db
from .auth import User, current_user
from .paths import DIR_SIZES
from .projects import get_project

router = APIRouter(prefix="/api")

STATE_LABELS = {
    "queued": "排队中", "dispatched": "准备容器", "running": "运行中", "initializing": "初始化项目",
    "starting_desktop": "启动图形环境", "building": "构建中", "repairing": "自动修复中", "validating": "校验中",
    "starting_game": "启动游戏", "testing": "游戏测试中", "cancelling": "取消中", "succeeded": "已完成（测试通过）",
    "built_untested": "构建通过·未完成游戏测试", "needs_decision": "需要你决定", "failed": "失败", "cancelled": "已取消", "timed_out": "超时",
    "interrupted": "已中断",
}


def submit_task(request: Request, user: User, pid: str, kind: str, prompt: str, client_request_id: str,
                upload_ids: list[str]) -> dict:
    st = request.app.state
    prompt = prompt.strip()
    if not prompt:
        raise HTTPException(400, "需求不能为空")
    for uid in upload_ids:
        if not db.one("SELECT 1 FROM uploads WHERE id=? AND project_id=?", (uid, pid)):
            raise HTTPException(400, "所选日志不属于该项目")
    used = DIR_SIZES.get(st.layout.project(pid))  # last measured size; never walks the tree in the request
    used_mb = (used or 0) / (1024 * 1024)
    if used_mb > st.settings.project_disk_quota_mb:
        raise HTTPException(507, f"项目磁盘占用 {used_mb:.0f} MB 超过配额 {st.settings.project_disk_quota_mb} MB，请联系管理员清理")
    tid = secrets.token_hex(16)
    now = time.time()
    try:
        with db.tx() as c:
            c.execute("INSERT INTO tasks(id, project_id, user_id, kind, prompt, state, client_request_id, upload_ids, created_at, updated_at) "
                      "VALUES (?,?,?,?,?, 'queued', ?,?,?,?)",
                      (tid, pid, user.id, kind, prompt, client_request_id, json.dumps(upload_ids), now, now))
            names = [r["display_name"] for r in c.execute(
                f"SELECT display_name FROM uploads WHERE id IN ({','.join('?' * len(upload_ids))})", upload_ids)] if upload_ids else []
            c.execute("INSERT INTO messages(project_id, task_id, role, content, meta, dedupe_key, created_at) VALUES (?,?,?,?,?,?,?)",
                      (pid, tid, "user", prompt, db.jdumps({"kind": kind, "uploads": names}), f"task:{tid}:user", now))
            c.execute("UPDATE projects SET updated_at=? WHERE id=?", (now, pid))
    except sqlite3.IntegrityError as exc:
        dup = db.one("SELECT * FROM tasks WHERE project_id=? AND client_request_id=?", (pid, client_request_id))
        if dup:
            return dict(dup)  # retried request: same task, no duplicate
        if "tasks_one_active_per_project" in str(exc) or "tasks.project_id" in str(exc):
            raise HTTPException(409, "该项目已有排队或运行中的任务，请等待完成或取消后再提交")
        raise
    return dict(db.one("SELECT * FROM tasks WHERE id=?", (tid,)))


class TaskIn(BaseModel):
    prompt: str = Field(min_length=1, max_length=20000)
    kind: str = Field(default="develop", pattern="^(develop|repair)$")
    upload_ids: list[str] = Field(default_factory=list, max_length=10)
    client_request_id: str = Field(min_length=8, max_length=64)


@router.post("/projects/{pid}/tasks")
def create_task(pid: str, body: TaskIn, request: Request, user: User = Depends(current_user)):
    p = get_project(pid, user)
    if p["owner_id"] != user.id:
        raise HTTPException(403, "只能在自己的项目中提交任务")
    if body.kind == "repair" and not body.upload_ids:
        raise HTTPException(400, "日志修复任务需要至少选择一个上传的日志")
    t = submit_task(request, user, pid, body.kind, body.prompt, body.client_request_id, body.upload_ids)
    return {"task_id": t["id"], "state": t["state"]}


def get_task(tid: str, user: User) -> dict:
    row = db.one("SELECT t.*, p.owner_id FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.id=?", (tid,))
    if not row or (row["owner_id"] != user.id and not user.is_admin):
        raise HTTPException(404, "任务不存在")
    return dict(row)


def task_view(t: dict) -> dict:
    now = time.time()
    out = {k: t[k] for k in ("id", "project_id", "kind", "prompt", "state", "phase_detail", "attempt", "exit_reason", "exit_code",
                             "created_at", "started_at", "finished_at", "cancel_requested", "event_cursor")}
    out["state_label"] = STATE_LABELS.get(t["state"], t["state"])
    out["terminal"] = t["state"] in db.TERMINAL_STATES
    end = t["finished_at"] or now
    out["elapsed_s"] = round(end - t["started_at"], 1) if t["started_at"] else None
    out["result"] = db.jloads(t["result_json"], None)
    return out


@router.get("/tasks/{tid}")
def task_detail(tid: str, user: User = Depends(current_user)):
    t = get_task(tid, user)
    builds = db.query("SELECT id, attempt, build_no, status, test_status, jar_name, sha256, size, commit_sha, created_at FROM builds "
                      "WHERE task_id=? ORDER BY attempt", (tid,))
    tests = db.query("SELECT id, build_id, attempt, status, reason, data, evidence, created_at FROM test_results WHERE task_id=? ORDER BY attempt", (tid,))
    return {**task_view(t), "builds": [dict(b) for b in builds],
            "tests": [{**dict(x), "data": db.jloads(x["data"], {}), "evidence": db.jloads(x["evidence"], [])} for x in tests]}


@router.get("/tasks/{tid}/events")
def task_events(tid: str, after: int = 0, limit: int = 500, user: User = Depends(current_user)):
    get_task(tid, user)
    rows = db.query("SELECT seq, ts, type, data FROM task_events WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?", (tid, after, min(limit, 2000)))
    return [{"seq": r["seq"], "ts": r["ts"], "type": r["type"], "data": db.jloads(r["data"], {})} for r in rows]


@router.post("/tasks/{tid}/cancel")
def cancel_task(tid: str, user: User = Depends(current_user)):
    t = get_task(tid, user)
    if t["owner_id"] != user.id and not user.is_admin:
        raise HTTPException(403, "无权取消")
    now = time.time()
    with db.tx() as c:
        cur = c.execute("UPDATE tasks SET state='cancelled', exit_reason='cancelled_before_start', finished_at=?, updated_at=? "
                        "WHERE id=? AND state='queued'", (now, now, tid))
        if cur.rowcount:
            c.execute("INSERT OR IGNORE INTO messages(project_id, task_id, role, content, dedupe_key, created_at) VALUES (?,?,?,?,?,?)",
                      (t["project_id"], tid, "platform", "任务在开始前已取消。", f"task:{tid}:final", now))
            return {"state": "cancelled"}
        cur = c.execute(f"UPDATE tasks SET cancel_requested=1, updated_at=? WHERE id=? AND state IN ({','.join('?' * len(db.RUNNING_STATES))})",
                        (now, tid, *db.RUNNING_STATES))
    if cur.rowcount:
        return {"state": "cancelling"}
    return {"state": t["state"], "note": "任务已结束"}


@router.get("/tasks/{tid}/stream")
async def task_stream(tid: str, request: Request, user: User = Depends(current_user)):
    get_task(tid, user)
    last = request.headers.get("last-event-id") or request.query_params.get("after") or "0"
    try:
        cursor = max(0, int(last))
    except ValueError:
        cursor = 0

    async def gen():
        nonlocal cursor
        idle = 0.0
        yield "retry: 3000\n\n"
        while True:
            if await request.is_disconnected():
                return
            rows = await asyncio.to_thread(db.query, "SELECT seq, ts, type, data FROM task_events WHERE task_id=? AND seq>? ORDER BY seq LIMIT 200", (tid, cursor))
            for r in rows:
                cursor = r["seq"]
                payload = json.dumps({"seq": r["seq"], "ts": r["ts"], "type": r["type"], "data": db.jloads(r["data"], {})}, ensure_ascii=False)
                yield f"id: {r['seq']}\nevent: task_event\ndata: {payload}\n\n"
            t = await asyncio.to_thread(db.one, "SELECT state, phase_detail, event_cursor, cancel_requested, finished_at, started_at FROM tasks WHERE id=?", (tid,))
            state = dict(t)
            state["state_label"] = STATE_LABELS.get(t["state"], t["state"])
            yield f"event: state\ndata: {json.dumps(state, ensure_ascii=False)}\n\n"
            if not rows and t["state"] in db.TERMINAL_STATES and cursor >= t["event_cursor"]:
                yield "event: end\ndata: {}\n\n"
                return
            if rows:
                idle = 0.0
                continue
            idle += 1.0
            if idle >= 15:
                yield ": keepalive\n\n"
                idle = 0.0
            await asyncio.sleep(1.0)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
