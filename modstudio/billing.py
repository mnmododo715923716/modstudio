"""Billing: cost of every Claude Code run, per task, per project and in total.

Tokens come from Claude Code's own run accounting (msshared/usage.py); the price is the operator's
(MODSTUDIO_PRICE_*_PER_MTOK, USD per million tokens) and is stored with each record, so changing prices
never rewrites past costs.
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Request

from msshared import usage as usages
from . import db
from .auth import User, current_user, require_admin
from .projects import get_project

router = APIRouter(prefix="/api")

SUMS = ("SUM(input_tokens) input_tokens, SUM(output_tokens) output_tokens, SUM(cache_creation_tokens) cache_creation_tokens, "
        "SUM(cache_read_tokens) cache_read_tokens, SUM(cost_usd) cost_usd, COUNT(*) runs")


def record(c, task: dict, key: str, data: dict, prices: dict, created_at: float | None = None) -> float | None:
    """Store the usage of one agent run (an agent_end event); returns its cost, None if there was no usage."""
    u = usages.normalize(data.get("usage"))
    if u is None:
        return None
    cost = usages.cost(u, prices)
    c.execute("INSERT OR IGNORE INTO usage_records(project_id, task_id, user_id, purpose, session_id, source, input_tokens, output_tokens, "
              "cache_creation_tokens, cache_read_tokens, models, price_input, price_output, price_cache_write, price_cache_read, cost_usd, "
              "dedupe_key, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (task["project_id"], task["id"], task["user_id"], str(data.get("purpose") or "agent")[:40], str(data.get("session_id") or "")[:64],
               u["source"], u["input_tokens"], u["output_tokens"], u["cache_creation_input_tokens"], u["cache_read_input_tokens"],
               db.jdumps(u["models"]), prices["input"], prices["output"], prices["cache_write"], prices["cache_read"], cost, key,
               created_at or time.time()))
    return cost


def _totals(row) -> dict:
    d = dict(row) if row else {}
    out = {k: int(d.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens", "runs")}
    out["cost_usd"] = round(float(d.get("cost_usd") or 0), 6)
    return out


def task_cost(tid: str) -> dict:
    return _totals(db.one(f"SELECT {SUMS} FROM usage_records WHERE task_id=?", (tid,)))


def project_costs(pids: list[str]) -> dict[str, float]:
    if not pids:
        return {}
    rows = db.query(f"SELECT project_id, SUM(cost_usd) c FROM usage_records WHERE project_id IN ({','.join('?' * len(pids))}) "
                    "GROUP BY project_id", tuple(pids))
    return {r["project_id"]: round(float(r["c"] or 0), 6) for r in rows}


@router.get("/projects/{pid}/usage")
def project_usage(pid: str, request: Request, user: User = Depends(current_user)):
    get_project(pid, user)
    tasks = db.query(f"SELECT t.id, t.kind, t.prompt, t.state, t.created_at, {SUMS} FROM tasks t JOIN usage_records u ON u.task_id=t.id "
                     "WHERE t.project_id=? GROUP BY t.id ORDER BY t.created_at DESC LIMIT 200", (pid,))
    return {"total": _totals(db.one(f"SELECT {SUMS} FROM usage_records WHERE project_id=?", (pid,))),
            "tasks": [{"task_id": r["id"], "kind": r["kind"], "prompt": r["prompt"][:200], "state": r["state"], "created_at": r["created_at"],
                       **_totals(r)} for r in tasks],
            "prices": request.app.state.settings.prices()}


@router.get("/usage")
def my_usage(request: Request, user: User = Depends(current_user)):
    """The signed-in user's projects and total."""
    rows = db.query(f"SELECT p.id, p.name, p.mod_id, p.deleted, {SUMS} FROM usage_records u JOIN projects p ON p.id=u.project_id "
                    "WHERE u.user_id=? GROUP BY p.id ORDER BY cost_usd DESC", (user.id,))
    return {"total": _totals(db.one(f"SELECT {SUMS} FROM usage_records WHERE user_id=?", (user.id,))),
            "projects": [{"project_id": r["id"], "name": r["name"], "mod_id": r["mod_id"], "deleted": bool(r["deleted"]), **_totals(r)} for r in rows],
            # Model calls that belong to no project (one-sentence requirement drafts): part of the total, listed apart.
            "drafts": _totals(db.one(f"SELECT {SUMS} FROM usage_records WHERE user_id=? AND project_id IS NULL", (user.id,))),
            "prices": request.app.state.settings.prices()}


@router.get("/admin/usage")
def all_usage(request: Request, admin: User = Depends(require_admin)):
    """Every project of every user, including deleted ones (their spending still happened)."""
    rows = db.query(f"SELECT p.id, p.name, p.mod_id, p.deleted, us.username, {SUMS} FROM usage_records u JOIN projects p ON p.id=u.project_id "
                    "JOIN users us ON us.id=p.owner_id GROUP BY p.id ORDER BY cost_usd DESC")
    return {"total": _totals(db.one(f"SELECT {SUMS} FROM usage_records")),
            "projects": [{"project_id": r["id"], "name": r["name"], "mod_id": r["mod_id"], "username": r["username"],
                          "deleted": bool(r["deleted"]), **_totals(r)} for r in rows],
            "drafts": _totals(db.one(f"SELECT {SUMS} FROM usage_records WHERE project_id IS NULL")),
            "prices": request.app.state.settings.prices()}
