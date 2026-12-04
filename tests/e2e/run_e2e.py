#!/usr/bin/env python3
"""End-to-end acceptance run against a live deployment (TEST MODE: fake model API).

Real: web container, host supervisor, per-task sandbox containers, Claude Code CLI,
minecraft-dev MCP, Gradle builds, JAR validation/publishing. Fake: the model behind
ANTHROPIC_BASE_URL (tests/fake_anthropic.py). Results do NOT verify a real provider.

  python tests/e2e/run_e2e.py --env-file ITEST.env --admin-password-file admin.pw --out report.json
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
TERMINAL = {"succeeded", "built_untested", "needs_decision", "failed", "cancelled", "timed_out", "interrupted"}
REPORT: dict = {"started": time.strftime("%Y-%m-%d %H:%M:%S"), "mode": "TEST MODE (fake model API)", "scenarios": {}}
LOCK = threading.Lock()


def log(*a):
    with LOCK:
        print(time.strftime("%H:%M:%S"), *a, flush=True)


def record(name, ok, **details):
    with LOCK:
        REPORT["scenarios"][name] = {"ok": bool(ok), **details}
    log(("PASS" if ok else "FAIL"), name, json.dumps(details, ensure_ascii=False, default=str)[:600])


class Client:
    def __init__(self, base, user, pw):
        self.c = httpx.Client(base_url=base, timeout=120)
        r = self.c.post("/api/auth/login", json={"username": user, "password": pw})
        r.raise_for_status()
        self.csrf = r.json()["csrf"]

    def get(self, url, **kw):
        for attempt in range(3):  # idempotent: retry keep-alive races / web restarts
            try:
                r = self.c.get(url, **kw)
                break
            except (httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadError):
                if attempt == 2:
                    raise
                time.sleep(2)
        r.raise_for_status()
        return r.json() if "json" in r.headers.get("content-type", "") else r

    def post(self, url, expect=200, **kw):
        kw.setdefault("headers", {})["X-CSRF-Token"] = self.csrf
        r = self.c.post(url, **kw)
        if expect is not None and r.status_code != expect:
            raise RuntimeError(f"{url} -> {r.status_code} {r.text[:300]}")
        return r


def wait_task(cl, tid, timeout=4200, until=TERMINAL):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        t = cl.get(f"/api/tasks/{tid}")
        if t["state"] != last:
            log(f"task {tid[:8]} -> {t['state']} {t['phase_detail']}")
            last = t["state"]
        if t["state"] in until:
            return t
        time.sleep(5)
    raise TimeoutError(f"task {tid} did not reach {until}")


def events(cl, tid):
    out, after = [], 0
    while True:
        batch = cl.get(f"/api/tasks/{tid}/events", params={"after": after, "limit": 2000})
        if not batch:
            return out
        out += batch
        after = batch[-1]["seq"]


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")


class Supervisor:
    def __init__(self, env_file, logf):
        self.env_file, self.logf, self.proc = env_file, logf, None

    def start(self):
        self.proc = subprocess.Popen([sys.executable, str(ROOT / "supervisor" / "runner_supervisor.py"), "--env-file", self.env_file],
                                     stdout=open(self.logf, "a"), stderr=subprocess.STDOUT)
        log("supervisor started pid", self.proc.pid)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        log("supervisor stopped")


def jar_listing(cl, bid):
    r = cl.c.get(f"/api/builds/{bid}/download")
    r.raise_for_status()
    z = zipfile.ZipFile(io.BytesIO(r.content))
    return hashlib.sha256(r.content).hexdigest(), z.namelist(), r.headers.get("x-artifact-sha256")


def create(cl, name, mod_id, profile, req):
    rid = uuid.uuid4().hex
    body = {"name": name, "mod_id": mod_id, "profile_id": profile, "requirements": req, "client_request_id": rid}
    a = cl.post("/api/projects", json=body).json()
    b = cl.post("/api/projects", json=body).json()  # simulated double click / network retry
    return a, b


def scenario_forge(cl, data_dir):
    a, b = create(cl, "矿石加工机", "orepro", "forge-1.20.1",
                  "开发一个 Minecraft 1.20.1 Forge 模组，增加自动加工矿石的机器，并设计纹理和 GUI。[[FAKE:BREAK_BUILD]]")
    record("duplicate_create_is_idempotent", a == {**b, "duplicate": False}, first=a, retry=b)
    pid, tid = a["project_id"], a["task_id"]
    # SSE: read a few events, "close the page", reconnect with Last-Event-ID later.
    first_ids = []
    with cl.c.stream("GET", f"/api/tasks/{tid}/stream", timeout=600) as r:
        for line in r.iter_lines():
            if line.startswith("id: "):
                first_ids.append(int(line[4:]))
                if len(first_ids) >= 5:
                    break
    log("SSE disconnected after ids", first_ids)
    t = wait_task(cl, tid)
    ids = []
    with cl.c.stream("GET", f"/api/tasks/{tid}/stream", headers={"Last-Event-ID": str(first_ids[-1])}, timeout=600) as r:
        for line in r.iter_lines():
            if line.startswith("id: "):
                ids.append(int(line[4:]))
            if line.startswith("event: end"):
                break
    record("sse_resume_after_disconnect", ids and ids[0] == first_ids[-1] + 1 and ids == sorted(set(ids)) and ids[-1] == t["event_cursor"],
           first=first_ids, resumed_from=first_ids[-1], resumed_first=ids[:3], last=ids[-1:], cursor=t["event_cursor"])
    evs = events(cl, tid)
    builds = [e["data"] for e in evs if e["type"] == "build_result"]
    test = next((e["data"] for e in evs if e["type"] == "game_test_result"), {})
    inits = [e["data"] for e in evs if e["type"] == "agent.agent_init"]
    record("forge_create_repair_build", t["state"] == "built_untested" and len(builds) == 2 and not builds[0]["ok"] and builds[0]["failure"] == "gradle"
           and builds[1]["ok"] and "error" in builds[0]["error_summary"].lower(),
           state=t["state"], builds=[(b["attempt"], b["ok"], b["failure"], b["duration_s"]) for b in builds],
           first_error=builds[0]["error_summary"][:300] if builds else None, repairs_used=(t["result"] or {}).get("repairs_used"))
    record("permission_mode_every_run", inits and all(i["permission_mode"] == "bypassPermissions" for i in inits)
           and all(not e["data"].get("permission_denials") for e in evs if e["type"] == "agent_end"),
           runs=[(i["session_id"], i["permission_mode"]) for i in inits])
    record("game_test_reported_blocked", test.get("status") == "blocked", status=test.get("status"), reason=test.get("reason"))
    probe = next((e["data"]["content"] for e in evs if e["type"] == "agent.tool_result" and "isolation probe" in (e["data"].get("content") or "")), "")
    record("sandbox_isolation_probe", "uid=1000" in probe and "docker.sock" in probe and "No such file" in probe and "/data" in probe,
           probe=probe[:900])
    mcp = [e["data"] for e in evs if e["type"] == "agent.tool_result" and (e["data"].get("name") or "").startswith("mcp__minecraft-dev__")]
    record("claude_calls_mcp_directly", bool(mcp) and not mcp[0]["is_error"], tool=mcp[0]["name"] if mcp else None, result=(mcp[0]["content"][:200] if mcp else None))
    bl = cl.get(f"/api/projects/{pid}/builds")
    b0 = bl["builds"][0]
    sha, names, hdr = jar_listing(cl, b0["id"])
    want = ["assets/orepro/textures/block/ore_processor_front_on.png", "assets/orepro/textures/block/ore_processor_front_on.png.mcmeta",
            "assets/orepro/textures/gui/ore_processor.png", "assets/orepro/blockstates/ore_processor.json", "assets/orepro/lang/zh_cn.json",
            "META-INF/mods.toml"]
    has_class = any(n.endswith("/ModContent.class") for n in names)
    record("jar_contains_code_and_assets_sha_matches", all(w in names for w in want) and has_class and sha == b0["sha256"] == hdr
           and b0["status"] == "candidate" and bl["latest_verified_build_id"] is None,
           build=b0["build_no"], sha256=sha, entries=len(names), status=b0["status"], test_status=b0["test_status"],
           metadata=b0["metadata"])
    msgs = cl.get(f"/api/projects/{pid}/messages")
    roles = [m["role"] for m in msgs]
    record("chat_roles_separated", roles[0] == "user" and "assistant" in roles and "build" in roles and "platform" in roles, roles=roles)
    sess = cl.get(f"/api/projects/{pid}")["sessions"]
    sid = sess[0]["session_id"] if sess else None
    transcript = Path(data_dir) / "projects" / pid / "claude" / "projects" / "workspace" / f"{sid}.jsonl"
    record("session_persisted_on_volume", bool(sid) and transcript.is_file() and sess[0]["transcript_persisted"],
           session=sid, transcript=str(transcript), size=transcript.stat().st_size if transcript.exists() else 0)
    return pid, sid


def scenario_continue(cl, pid, sid, data_dir):
    rid = uuid.uuid4().hex
    tid = cl.post(f"/api/projects/{pid}/tasks", json={"prompt": "再加一个锡块，并把它加入语言文件", "client_request_id": rid}).json()["task_id"]
    dup = cl.post(f"/api/projects/{pid}/tasks", json={"prompt": "再加一个锡块，并把它加入语言文件", "client_request_id": rid}).json()["task_id"]
    t = wait_task(cl, tid)
    evs = events(cl, tid)
    resumed = [e for e in evs if e["type"] == "session_resumed"]
    inits = [e["data"]["session_id"] for e in evs if e["type"] == "agent.agent_init"]
    reply = next((m["content"] for m in reversed(cl.get(f"/api/projects/{pid}/messages")) if m["role"] == "assistant" and m["task_id"] == tid), "")
    record("continue_resumes_same_session", dup == tid and resumed and inits and all(s == sid for s in inits) and "包含上一轮对话" in reply,
           state=t["state"], inits=inits, reply=reply[:200], duplicate_returned_same=dup == tid)
    return tid


def scenario_log_repair(cl, pid):
    log_text = ("[12:01:02] [main/INFO] [net.minecraftforge.fml.loading.FMLLoader/]: Loading\n"
                "[12:01:09] [Render thread/ERROR] [net.minecraft.client.Minecraft/]: Unreported exception thrown!\n"
                "java.lang.NullPointerException: Cannot invoke \"Object.toString()\" because \"value\" is null\n"
                "\tat com.modstudio.orepro.ModContent.<clinit>(ModContent.java:5)\n")
    up = cl.post(f"/api/projects/{pid}/uploads", files={"file": ("latest.log", log_text.encode(), "text/plain")}).json()
    before = cl.get(f"/api/projects/{pid}/builds")["builds"]
    tid = cl.post(f"/api/projects/{pid}/tasks", json={"prompt": "游戏启动崩溃了，请根据日志修复", "kind": "repair", "upload_ids": [up["id"]],
                                                      "client_request_id": uuid.uuid4().hex}).json()["task_id"]
    t = wait_task(cl, tid)
    evs = events(cl, tid)
    read_log = any(e["type"] == "agent.tool_use" and "/task/in/uploads/" in (e["data"].get("input") or "") for e in evs)
    after = cl.get(f"/api/projects/{pid}/builds")["builds"]
    old_ok = all(cl.c.get(f"/api/builds/{b['id']}/download").status_code == 200 for b in before)
    record("log_repair_new_build_old_kept", t["state"] == "built_untested" and read_log and len(after) == len(before) + 1 and old_ok,
           upload=up, builds_before=[b["build_no"] for b in before], builds_after=[b["build_no"] for b in after], old_downloadable=old_ok)


def scenario_session_lost(cl, pid, data_dir):
    proj = cl.get(f"/api/projects/{pid}")
    sid = proj["sessions"][-1]["session_id"] if proj["sessions"] else None
    for f in (Path(data_dir) / "projects" / pid / "claude" / "projects" / "workspace").glob("*.jsonl"):
        f.unlink()
    tid = cl.post(f"/api/projects/{pid}/tasks", json={"prompt": "继续：再加一个锡块", "client_request_id": uuid.uuid4().hex}).json()["task_id"]
    t = wait_task(cl, tid)
    evs = events(cl, tid)
    rebuilt = [e["data"] for e in evs if e["type"] == "session_rebuilt"]
    sess = cl.get(f"/api/projects/{pid}")["sessions"]
    msgs = [m["content"] for m in cl.get(f"/api/projects/{pid}/messages") if m["role"] == "platform" and m["task_id"] == tid]
    tasklog = (Path(data_dir) / "projects" / pid / "workspace" / "docs" / "TASK_LOG.md").read_text(encoding="utf-8")
    record("lost_session_rebuilt_from_summary", t["state"] == "built_untested" and rebuilt and sess[-1]["origin"] == "rebuilt_from_summary"
           and sess[-1]["parent_session_id"] == sid and any("摘要" in m for m in msgs) and tasklog.count("## ") >= 4,
           previous=sid, new=sess[-1]["session_id"], origin=sess[-1]["origin"], notice=msgs[:1], task_log_entries=tasklog.count("## "))


def scenario_other_loader(cl, name, mod_id, profile):
    a, _ = create(cl, name, mod_id, profile, f"开发一个 {profile} 模组：增加矿石加工机及其纹理和 GUI。")
    t = wait_task(cl, a["task_id"])
    bl = cl.get(f"/api/projects/{a['project_id']}/builds")["builds"]
    ok = t["state"] == "built_untested" and bl and bl[0]["status"] == "candidate"
    details = {"state": t["state"], "elapsed_s": t["elapsed_s"]}
    if bl:
        sha, names, hdr = jar_listing(cl, bl[0]["id"])
        meta_file = "fabric.mod.json" if profile.startswith("fabric") else "META-INF/neoforge.mods.toml"
        ok = ok and meta_file in names and sha == hdr and "assets/%s/textures/gui/ore_processor.png" % mod_id in names
        details.update(jar=bl[0]["jar_name"], sha256=sha, metadata=bl[0]["metadata"])
    record(f"e2e_{profile}", ok, **details)
    return a["project_id"]


def scenario_cancel(cl, pid):
    tid = cl.post(f"/api/projects/{pid}/tasks", json={"prompt": "[[FAKE:SLOW]] 执行一个很长的步骤", "client_request_id": uuid.uuid4().hex}).json()["task_id"]
    t0 = time.time()
    while time.time() - t0 < 900:
        if any(e["type"] == "agent.tool_use" and "sleep" in (e["data"].get("input") or "") for e in events(cl, tid)):
            break
        time.sleep(3)
    name = cl.get(f"/api/tasks/{tid}")
    cname = None
    ps = docker("ps", "--filter", f"label=modstudio.task={tid}", "--format", "{{.Names}}").stdout.strip()
    cname = ps or None
    procs = docker("exec", cname, "ps", "-eo", "pid,comm").stdout if cname else ""
    cl.post(f"/api/tasks/{tid}/cancel")
    t = wait_task(cl, tid, timeout=600)
    gone = docker("ps", "-a", "--filter", f"label=modstudio.task={tid}", "--format", "{{.Names}}").stdout.strip() == ""
    nxt = cl.post(f"/api/projects/{pid}/tasks", json={"prompt": "取消后继续提交", "client_request_id": uuid.uuid4().hex}, expect=None)
    record("cancel_kills_everything_and_releases_lock", t["state"] == "cancelled" and gone and nxt.status_code == 200,
           state=t["state"], container=cname, processes_before_cancel=procs.strip().splitlines()[:30], container_removed=gone,
           next_submit=nxt.status_code)
    return nxt.json().get("task_id") if nxt.status_code == 200 else None


def scenario_restarts(cl, pid, sup, env_file):
    tid = cl.post(f"/api/projects/{pid}/tasks", json={"prompt": "[[FAKE:SLOW]] 长任务（重启测试）", "client_request_id": uuid.uuid4().hex}).json()["task_id"]
    t0 = time.time()
    while time.time() - t0 < 900 and not any(e["type"] == "agent.tool_use" for e in events(cl, tid)):
        time.sleep(3)
    cursor_before = cl.get(f"/api/tasks/{tid}")["event_cursor"]
    sup.stop()
    still_running = docker("ps", "--filter", f"label=modstudio.task={tid}", "--format", "{{.Names}}").stdout.strip()
    subprocess.run(["docker", "compose", "-p", "modstudio-itest", "--env-file", env_file, "restart", "web"], cwd=ROOT, capture_output=True)
    time.sleep(8)
    sup.start()
    time.sleep(25)
    state_mid = cl.get(f"/api/tasks/{tid}")
    cl.post(f"/api/tasks/{tid}/cancel")
    t = wait_task(cl, tid, timeout=600)
    evs = events(cl, tid)
    seqs = [e["seq"] for e in evs]
    supervisor_log = Path(sup.logf).read_text(errors="replace")
    record("supervisor_and_web_restart_recovery", bool(still_running) and "adopted existing container" in supervisor_log
           and state_mid["state"] not in TERMINAL and t["state"] == "cancelled" and seqs == list(range(1, len(seqs) + 1)),
           container_survived_supervisor_stop=still_running, cursor_before=cursor_before, state_after_restart=state_mid["state"],
           final=t["state"], events=len(seqs), contiguous=seqs == list(range(1, len(seqs) + 1)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", required=True)
    ap.add_argument("--admin-password-file", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    env = dict(l.split("=", 1) for l in Path(a.env_file).read_text().splitlines() if "=" in l and not l.startswith("#"))
    base = env["MODSTUDIO_INTERNAL_URL"]
    data_dir = env["MODSTUDIO_HOST_DATA_DIR"]
    sup = Supervisor(a.env_file, str(Path(a.out).with_suffix(".supervisor.log")))
    sup.start()
    try:
        admin = Client(base, "admin", Path(a.admin_password_file).read_text().strip())
        admin.post("/api/admin/users", json={"username": "player", "password": "player-pass-123"}, expect=None)
        admin.post("/api/admin/users", json={"username": "intruder", "password": "intruder-pass-123"}, expect=None)
        cl = Client(base, "player", "player-pass-123")
        results = {}

        def run(name, fn, *args):
            try:
                results[name] = fn(*args)
            except Exception as exc:
                record(name, False, exception=f"{type(exc).__name__}: {exc}")

        th_fabric = threading.Thread(target=run, args=("fabric", scenario_other_loader, cl, "Fabric 矿机", "fabore", "fabric-1.20.1"))
        th_fabric.start()
        run("forge", scenario_forge, cl, data_dir)
        th_fabric.join()
        run("neoforge", scenario_other_loader, cl, "NeoForge 矿机", "neoore", "neoforge-1.21.1")
        pid, sid = results.get("forge") or (None, None)
        if pid:
            intr = Client(base, "intruder", "intruder-pass-123")
            denied = [intr.c.get(u).status_code for u in (f"/api/projects/{pid}", f"/api/projects/{pid}/builds", f"/api/projects/{pid}/export")]
            b = cl.get(f"/api/projects/{pid}/builds")["builds"]
            denied.append(intr.c.get(f"/api/builds/{b[0]['id']}/download").status_code if b else 404)
            record("cross_account_access_denied", all(code == 404 for code in denied), codes=denied)
            run("continue", scenario_continue, cl, pid, sid, data_dir)
            run("log_repair", scenario_log_repair, cl, pid)
            run("session_lost", scenario_session_lost, cl, pid, data_dir)
        fab = results.get("fabric")
        if fab:
            follow = None
            run("cancel", lambda: results.__setitem__("follow", scenario_cancel(cl, fab)))
            if results.get("follow"):
                wait_task(cl, results["follow"])
            run("restarts", scenario_restarts, cl, fab, sup, a.env_file)
        health = admin.get("/api/admin/health")
        REPORT["admin_health"] = {"scheduler_online": health["scheduler"]["online"], "task_counts": health["scheduler"]["task_counts"],
                                  "mcp": health["dependencies"]["mcp"], "claude_code": health["dependencies"]["claude_code"]}
    finally:
        sup.stop()
        REPORT["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
        REPORT["passed"] = sum(1 for s in REPORT["scenarios"].values() if s["ok"])
        REPORT["failed"] = [k for k, s in REPORT["scenarios"].items() if not s["ok"]]
        Path(a.out).write_text(json.dumps(REPORT, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        log("REPORT", REPORT["passed"], "passed; failed:", REPORT["failed"])


if __name__ == "__main__":
    main()
