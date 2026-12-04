"""Ingest runner events (forwarded by the supervisor), archive builds, finalize tasks.

Every handler is idempotent (unique keys on builds/test_results/messages), so a
re-sent event batch never duplicates a build, a message or a publication.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path

from msshared import decision as decisions
from msshared import jarcheck
from . import billing, db, dbplace
from .config import redact
from .paths import DIR_SIZES, inside
from .untrusted import UntrustedFileError, copy_out, read_text as read_untrusted_text

PHASE_STATES = {"running", "initializing", "starting_desktop", "building", "repairing", "validating", "starting_game", "testing"}
SAFE_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,150}$")
MAX_JAR_BYTES = 512 * 1024 * 1024
MAX_BUILD_LOG_BYTES = 20 * 1024 * 1024
RESULT_TO_STATE = {
    "succeeded": "succeeded", "built_untested": "built_untested", "needs_decision": "needs_decision", "build_failed": "failed", "test_failed": "failed",
    "agent_failed": "failed", "init_failed": "failed", "runner_error": "failed", "timed_out": "timed_out", "cancelled": "cancelled",
    "terminated": "interrupted",
}
RESULT_LABELS = {
    "succeeded": "构建、校验与 MCP 游戏测试均通过", "built_untested": "构建与校验通过，但游戏测试未完成",
    "needs_decision": "AI 需要你做一个决定，本轮未构建",
    "build_failed": "构建失败", "test_failed": "游戏测试失败", "agent_failed": "Agent 运行失败", "init_failed": "项目初始化失败",
    "runner_error": "平台运行器错误", "timed_out": "超时", "cancelled": "已取消",
    "terminated": "任务被终止（容器收到停止信号；进度与结果已保存，可再次提交继续）",
}


def _msg(c, pid: str, tid: str, role: str, content: str, key: str, meta: dict | None = None) -> None:
    c.execute("INSERT OR IGNORE INTO messages(project_id, task_id, role, content, meta, dedupe_key, created_at) VALUES (?,?,?,?,?,?,?)",
              (pid, tid, role, redact(content), db.jdumps(meta or {}), key, time.time()))


class Ingestor:
    def __init__(self, state):
        self.st = state  # app.state: settings, layout, profiles

    # ----------------------------------------------------------------- events
    def ingest(self, tid: str, events: list[dict]) -> int:
        task = db.one("SELECT t.*, p.mod_id, p.profile_id, p.claude_session_id FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.id=?", (tid,))
        if not task:
            raise KeyError(tid)
        task = dict(task)
        for ev in sorted(events, key=lambda e: int(e.get("seq", 0))):
            seq = int(ev["seq"])
            typ = str(ev.get("type", ""))[:64]
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            data = json.loads(redact(json.dumps(data, ensure_ascii=False)))
            if db.one("SELECT 1 FROM task_events WHERE task_id=? AND seq=?", (tid, seq)):
                continue
            self.handle(task, seq, typ, data)
            with db.tx() as c:
                c.execute("INSERT OR IGNORE INTO task_events(task_id, seq, ts, type, data) VALUES (?,?,?,?,?)",
                          (tid, seq, float(ev.get("ts", time.time())), typ, db.jdumps(data)))
                c.execute("UPDATE tasks SET event_cursor=MAX(event_cursor, ?), heartbeat_at=?, updated_at=? WHERE id=?", (seq, time.time(), time.time(), tid))
        row = db.one("SELECT event_cursor FROM tasks WHERE id=?", (tid,))
        return row["event_cursor"]

    def handle(self, task: dict, seq: int, typ: str, data: dict) -> None:
        tid, pid = task["id"], task["project_id"]
        key = f"task:{tid}:ev:{seq}"
        if typ == "phase" and data.get("phase") in PHASE_STATES:
            with db.tx() as c:
                c.execute(f"UPDATE tasks SET state=?, phase_detail=?, updated_at=? WHERE id=? AND state NOT IN ({','.join('?' * len(db.TERMINAL_STATES))})",
                          (data["phase"], str(data.get("detail", ""))[:300], time.time(), tid, *db.TERMINAL_STATES))
        elif typ == "assistant_message" and data.get("text"):
            with db.tx() as c:
                _msg(c, pid, tid, "assistant", data["text"], key, {"purpose": data.get("purpose")})
        elif typ in ("session_rebuilt",):
            with db.tx() as c:
                _msg(c, pid, tid, "platform", data.get("notice", "会话已重建"), key, {"previous_session_id": data.get("previous_session_id")})
        elif typ == "agent_end":
            self.record_session(task, data)
            with db.tx() as c:
                billing.record(c, task, f"task:{tid}:usage:{seq}", data, self.st.settings.prices())
            denials = data.get("permission_denials") or []
            if denials or (data.get("permission_mode") and data.get("permission_mode") != "bypassPermissions"):
                with db.tx() as c:
                    _msg(c, pid, tid, "platform", f"警告：Claude 运行的权限模式为 {data.get('permission_mode')}，被拒绝的工具调用 {len(denials)} 个。", key, {"denials": denials[:10]})
            if data.get("outcome") not in ("ok", None):
                with db.tx() as c:
                    _msg(c, pid, tid, "platform", f"Claude 运行未成功：{data.get('detail')}", key, {"outcome": data.get("outcome")})
        elif typ == "agent.agent_notice" and "has no effect" in str(data.get("line", "")):
            with db.tx() as c:
                _msg(c, pid, tid, "platform", "提示：本部署中 Claude Code 对“关键路径删除”（删除工作目录本身、其父目录或 HOME）仍会拒绝，"
                     "CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS 未生效（WSL2 内核容器无法查询 Windows 注册表，官方已知限制）；其余工具调用全部自动放行。",
                     f"task:{tid}:rm_notice", {"line": data.get("line")})
        elif typ == "build_result":
            ok = data.get("ok")
            text = (f"第 {data.get('attempt')} 次最终构建{'通过' if ok else '失败'}（{data.get('duration_s')} 秒，JDK {data.get('jdk')}，源码 {str(data.get('commit', ''))[:10]}）"
                    + ("" if ok else f"\n失败类型：{data.get('failure')}\n{str(data.get('error_summary', ''))[-1500:]}"))
            with db.tx() as c:
                _msg(c, pid, tid, "build", text, key, {"attempt": data.get("attempt"), "ok": ok, "failure": data.get("failure")})
        elif typ == "build_candidate":
            self.archive_candidate(task, data, key)
        elif typ == "game_test_result":
            self.record_test(task, data, key)
        elif typ == "decision_required":
            # The runner is not trusted to produce clean markup: re-validate before it reaches the page.
            found = decisions.normalize(data, str(data.get("source", "reply")))
            if found:
                with db.tx() as c:
                    _msg(c, pid, tid, "assistant", found["question"], key, {"decision": found})
        elif typ == "task_result":
            # A late or replayed result never rewrites a task that already ended.
            with db.tx() as c:
                c.execute(f"UPDATE tasks SET result_json=?, updated_at=? WHERE id=? AND state NOT IN ({','.join('?' * len(db.TERMINAL_STATES))})",
                          (db.jdumps(data), time.time(), tid, *db.TERMINAL_STATES))

    # ----------------------------------------------------------------- sessions
    def record_session(self, task: dict, data: dict) -> None:
        sid = data.get("session_id")
        if not sid or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid):
            return
        pid, tid = task["project_id"], task["id"]
        current = db.one("SELECT claude_session_id FROM projects WHERE id=?", (pid,))["claude_session_id"]
        rebuilt = db.one("SELECT data FROM task_events WHERE task_id=? AND type='session_rebuilt' ORDER BY seq DESC LIMIT 1", (tid,))
        if sid == current:
            origin, parent = "resumed", None
        elif rebuilt:
            origin, parent = "rebuilt_from_summary", db.jloads(rebuilt["data"], {}).get("previous_session_id")
        else:
            origin, parent = "new", current
        with db.tx() as c:
            c.execute("INSERT OR IGNORE INTO claude_sessions(project_id, session_id, origin, parent_session_id, task_id, transcript_persisted, created_at) "
                      "VALUES (?,?,?,?,?,?,?)", (pid, sid, origin, parent, tid, int(bool(data.get("transcript_persisted"))), time.time()))
            if data.get("transcript_persisted"):
                c.execute("UPDATE claude_sessions SET transcript_persisted=1 WHERE project_id=? AND session_id=?", (pid, sid))
            c.execute("UPDATE projects SET claude_session_id=?, updated_at=? WHERE id=?", (sid, time.time(), pid))

    # ----------------------------------------------------------------- builds
    def archive_candidate(self, task: dict, data: dict, key: str) -> None:
        tid, pid = task["id"], task["project_id"]
        attempt = int(data.get("attempt", 0))
        if db.one("SELECT 1 FROM builds WHERE task_id=? AND attempt=?", (tid, attempt)):
            return
        jar_name = str(data.get("jar_name", ""))
        out = self.st.layout.task_out(tid)
        profile = self.st.profiles[task["profile_id"]]
        # The task container can rewrite its output at any time: take ONE private copy (descriptor-checked,
        # no symlinks), validate that copy and publish exactly that copy. The original path is never reopened.
        staging = self.st.layout.artifacts(pid) / ".staging"
        staging.mkdir(parents=True, exist_ok=True)
        private = staging / f"{tid}-{attempt}-{os.urandom(6).hex()}.jar"
        private_log = private.with_suffix(".log")
        reasons = []
        if not SAFE_FILE.match(jar_name) or not jar_name.endswith(".jar"):
            reasons.append("JAR 文件名不安全")
        else:
            try:
                copy_out(out, ["builds", str(attempt), jar_name], private, MAX_JAR_BYTES)
            except (UntrustedFileError, OSError) as exc:
                reasons.append(f"候选 JAR 不在任务输出目录内或不是普通文件：{exc}")
        insp = jarcheck.inspect_jar(private, profile, task["mod_id"]) if not reasons else {"ok": False, "errors": reasons}
        if insp.get("ok") and data.get("sha256") and insp.get("sha256") != data.get("sha256"):
            insp["ok"] = False
            insp.setdefault("errors", []).append("控制程序计算的 SHA-256 与构建记录不一致")
        status = "candidate" if insp.get("ok") else "rejected"
        has_log = False
        try:
            copy_out(out, ["builds", str(attempt), "build.log"], private_log, MAX_BUILD_LOG_BYTES)
            has_log = True
        except (UntrustedFileError, OSError):
            pass
        try:
            with db.tx() as c:
                build_no = c.execute("SELECT COALESCE(MAX(build_no), 0) + 1 FROM builds WHERE project_id=?", (pid,)).fetchone()[0]
                dest_dir = self.st.layout.artifacts(pid) / str(build_no)
                stored = dest_dir / jar_name if status == "candidate" else None
                dest_dir.mkdir(parents=True, exist_ok=True)
                if stored is not None:
                    os.replace(private, stored)  # atomic publish of the validated private copy
                log_dest = None
                if has_log:
                    log_dest = dest_dir / "build.log"
                    with open(private_log, "rb") as f, open(log_dest, "wb") as g:
                        g.write(redact(f.read(MAX_BUILD_LOG_BYTES).decode("utf-8", "replace")).encode())
                meta = insp.get("metadata", {})
                c.execute("INSERT INTO builds(project_id, task_id, attempt, build_no, status, jar_name, stored_path, log_path, sha256, size, commit_sha, "
                          "tree_sha, minecraft, loader, loader_version, jdk, mod_version, metadata, inspection, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (pid, tid, attempt, build_no, status, jar_name, str(stored or ""), str(log_dest or ""), insp.get("sha256", ""),
                           insp.get("size", 0), str(data.get("commit", ""))[:64], str(data.get("tree", ""))[:64], profile["minecraft"],
                           profile["loader"], profile["loader_version"], profile["gradle"]["jdk"], meta.get("version"), db.jdumps(meta),
                           db.jdumps({k: v for k, v in insp.items() if k != "resources"} | {"resources": insp.get("resources")}), time.time()))
                if status == "candidate":
                    c.execute("UPDATE projects SET latest_build_id=last_insert_rowid(), updated_at=? WHERE id=?", (time.time(), pid))
                text = (f"构建 #{build_no}：{jar_name}（{insp.get('size', 0)} 字节，SHA-256 {str(insp.get('sha256', ''))[:16]}…）已归档为候选版本，游戏测试待定。"
                        if status == "candidate" else f"候选 JAR 未通过控制程序复核，已拒绝发布：{'; '.join(insp.get('errors', []))[:800]}")
                _msg(c, pid, tid, "build", text, key, {"build_no": build_no, "status": status})
        finally:
            for leftover in (private, private_log):  # rejected copy, or a publish that did not happen
                try:
                    leftover.unlink()
                except OSError:
                    pass

    def record_test(self, task: dict, data: dict, key: str) -> None:
        tid, pid = task["id"], task["project_id"]
        attempt = int(data.get("attempt", 0))
        build = db.one("SELECT id, build_no FROM builds WHERE task_id=? AND attempt=?", (tid, attempt))
        evidence: list[str] = []
        if build and data.get("evidence_dir"):
            out = self.st.layout.task_out(tid)
            src_dir = out / "mcp" / f"attempt-{attempt}"
            dest = self.st.layout.artifacts(pid) / str(build["build_no"]) / "mcp"
            budget = self.st.settings.mcp_evidence_max_mb * 1024 * 1024
            if inside(out, src_dir) and src_dir.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                # The listing only supplies names; every file is then opened component by component with
                # O_NOFOLLOW, so a file swapped for a symlink after the listing is refused, not followed.
                for name in sorted(x.name for x in src_dir.iterdir()):
                    if not SAFE_FILE.match(name) or budget <= 0:
                        continue
                    tmp = dest / f".{name}.part"
                    try:
                        size, _ = copy_out(out, ["mcp", f"attempt-{attempt}", name], tmp, budget)
                    except (UntrustedFileError, OSError):
                        continue
                    os.replace(tmp, dest / name)
                    budget -= size
                    evidence.append(name)
        status = str(data.get("status", "unknown"))
        stored = {k: data.get(k) for k in ("status", "reason", "calls", "commit", "jar_sha256", "mcp")}
        with db.tx() as c:
            c.execute("INSERT OR IGNORE INTO test_results(build_id, task_id, attempt, status, reason, data, evidence, created_at) VALUES (?,?,?,?,?,?,?,?)",
                      (build["id"] if build else None, tid, attempt, status, str(data.get("reason", ""))[:2000], db.jdumps(stored), db.jdumps(evidence), time.time()))
            if build:
                c.execute("UPDATE builds SET test_status=?, status=CASE WHEN ? IN ('failed','error') AND status='candidate' THEN 'test_failed' ELSE status END WHERE id=?",
                          (status, status, build["id"]))
            label = {"passed": "通过", "failed": "失败", "error": "出错", "blocked": "受阻（未执行）", "not_executed": "未执行",
                     "completed_unjudged": "已完成但无法判定"}.get(status, status)
            _msg(c, pid, tid, "platform", f"MCP 游戏测试结果：{label}。{data.get('reason', '')}", key, {"status": status, "attempt": attempt})

    # ----------------------------------------------------------------- finalize
    def finalize(self, tid: str, exit_code: int | None, reason: str, run_id: str | None = None) -> str:
        """Called once the supervisor confirmed the container is gone. Idempotent.

        With a run_id (supervisors since 2026-11-06 label every container with one and the runner writes it
        into result.json), only a result of exactly that run counts: a result.json left by an earlier run of
        the same task can never make this run look successful."""
        t = db.one("SELECT * FROM tasks WHERE id=?", (tid,))
        if not t or t["state"] in db.TERMINAL_STATES:
            return t["state"] if t else "unknown"

        def ours(r) -> bool:
            return isinstance(r, dict) and (run_id is None or r.get("run_id") == run_id)

        result = db.jloads(t["result_json"], None)
        result = result if ours(result) else None
        stale = None
        if result is None:
            try:
                found = db.jloads(read_untrusted_text(self.st.layout.task_out(tid), ["result.json"], 2_000_000), None)
            except (UntrustedFileError, OSError):
                found = None
            if found is not None:
                if ours(found):
                    result = found
                elif isinstance(found, dict):
                    stale = found.get("run_id") or "no run id"
        status = (result or {}).get("status")
        if status in RESULT_TO_STATE:
            state = RESULT_TO_STATE[status]
            exit_reason = status
        elif reason == "timeout":
            state, exit_reason = "timed_out", "task_deadline"
        elif t["cancel_requested"]:
            state, exit_reason = "cancelled", "cancelled"
        else:
            state, exit_reason = "interrupted", reason or "container_exited_without_result"
            if stale is not None:
                exit_reason = f"{exit_reason}; ignored result.json of another run ({stale})"[:200]
        now = time.time()
        pid = t["project_id"]
        DIR_SIZES.refresh(self.st.layout.project(pid))  # a task is what grows a project: re-measure for the quota
        with db.tx() as c:
            if state == "succeeded":
                b = c.execute("SELECT id, build_no, status, test_status FROM builds WHERE task_id=? ORDER BY attempt DESC LIMIT 1", (tid,)).fetchone()
                if b and b["status"] == "candidate" and b["test_status"] == "passed":
                    c.execute("UPDATE builds SET status='verified' WHERE id=?", (b["id"],))
                    c.execute("UPDATE projects SET latest_verified_build_id=?, updated_at=? WHERE id=?", (b["id"], now, pid))
                else:
                    state, exit_reason = "built_untested", "verification_record_missing"
            cur = c.execute(f"UPDATE tasks SET state=?, exit_reason=?, exit_code=?, finished_at=?, updated_at=?, result_json=COALESCE(result_json, ?) "
                            f"WHERE id=? AND state NOT IN ({','.join('?' * len(db.TERMINAL_STATES))})",
                            (state, exit_reason, exit_code, now, now, db.jdumps(result) if result else None, tid, *db.TERMINAL_STATES))
            if cur.rowcount:
                label = RESULT_LABELS.get(status or "", {"interrupted": "任务被中断（容器在产生结果前结束；源码与日志已保留，可再次提交继续）",
                                                         "timed_out": "任务超时", "cancelled": "任务已取消"}.get(state, state))
                detail = (result or {}).get("reason") or reason or ""
                spent = c.execute("SELECT COUNT(*) n, SUM(input_tokens + cache_creation_tokens + cache_read_tokens) i, SUM(output_tokens) o, "
                                  "SUM(cost_usd) usd FROM usage_records WHERE task_id=?", (tid,)).fetchone()
                cost = (f"\n本轮费用：${spent['usd']:.4f}（输入 {spent['i']:,} token，输出 {spent['o']:,} token）" if spent["n"] else "")
                _msg(c, pid, tid, "platform", f"任务结束：{label}。{detail}{cost}", f"task:{tid}:final", {"state": state, "status": status})
        if cur.rowcount:
            dbplace.after_task(self.st.settings)  # volume mode: copy the database to the data folder when due
        return state
