"""Fault injection for the platform stability fixes (fix.md P0-1..4, P1-1..7; VERIFICATION §17).

Fakes stand in for Docker and the web; nothing touches a real queue or container."""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "supervisor"))
import runner_supervisor as rs  # noqa: E402

TID, TID2, PID = "a" * 32, "b" * 32, "c" * 32


# ----------------------------------------------------------------------------- fakes
class FakeApi:
    def __init__(self):
        self.calls = []          # successful calls only
        self.failed = []
        self.hb_tasks = []
        self.claims = []
        self.fail = {}           # substring of path -> number of calls to fail
        self.cursor = {}

    def call(self, method, path, body=None, timeout=30):
        for key, n in list(self.fail.items()):
            if key in path and n > 0:
                self.fail[key] = n - 1
                self.failed.append((path, body))
                raise urllib.error.URLError("injected failure")
        self.calls.append((path, body))
        if path.endswith("/heartbeat"):
            return {"tasks": self.hb_tasks}
        if path.endswith("/claim"):
            return {"task": self.claims.pop(0) if self.claims else None}
        if path.endswith("/events"):
            tid = path.split("/")[3]
            self.cursor[tid] = max([self.cursor.get(tid, 0)] + [e["seq"] for e in body["events"]])
            return {"cursor": self.cursor[tid]}
        if path.endswith("/started"):
            return {"ok": True, "state": "running"}
        if path.endswith("/finished"):
            return {"state": "interrupted"}
        if path.endswith("/release"):
            return {"state": "queued", "released": True}
        return {}

    def posted(self, tid=TID):
        return [e["seq"] for p, b in self.calls if p == f"/internal/tasks/{tid}/events" for e in b["events"]]

    def paths(self, suffix):
        return [(p, b) for p, b in self.calls if p.endswith(suffix)]


class FakeDocker:
    """Containers keyed by name: {"task", "state", "exit", "run", "id"}."""
    def __init__(self, sup_id="sup"):
        self.sup_id = sup_id
        self.containers = {}
        self.calls = []
        self.ps = "ok"          # ok | fail | timeout | corrupt
        self.inspect = "ok"     # ok | fail
        self.run = "ok"         # ok | fail | timeout_created
        self.daemon_up = True
        self.seed_delay = 0.0
        self.seeding = 0
        self.max_seeding = 0
        self.lock = threading.Lock()
        self.env_files = []

    def add(self, name, tid, state="running", exit_code=0, run_id="1-x"):
        self.containers[name] = {"task": tid, "state": state, "exit": exit_code, "run": run_id, "id": "id-" + name}

    def __call__(self, *args, timeout=120, check=False):
        self.calls.append(args)
        ok = lambda out="": subprocess.CompletedProcess(args, 0, out, "")
        err = lambda msg, rc=1: subprocess.CompletedProcess(args, rc, "", msg)
        cmd = args[0]
        if cmd == "ps":
            if self.ps == "fail":
                return err("error during connect: the Docker daemon is not responding")
            if self.ps == "timeout":
                raise subprocess.TimeoutExpired(args, timeout)
            if self.ps == "corrupt":
                return ok("{not json\n")
            lines = [json.dumps({"Names": n, "ID": c["id"], "State": c["state"],
                                 "Labels": f"modstudio.task={c['task']},modstudio.supervisor={self.sup_id},modstudio.run={c['run']},modstudio.project={PID}"})
                     for n, c in self.containers.items()]
            return ok("\n".join(lines) + "\n")
        if cmd == "inspect":
            name = args[-1]
            if self.inspect == "fail":
                return err("Cannot connect to the Docker daemon")
            c = self.containers.get(name)
            if c is None:
                return err(f"Error: No such container: {name}")
            if "{{json .State}}" in args:
                st = {"Status": c["state"], "ExitCode": c["exit"] if c["state"] == "exited" else 0, "OOMKilled": False}
                return ok(json.dumps(st))
            return ok(f"{c['id']} {c['task']}")
        if cmd == "run":
            if "sh" in args and any("seed-tmp" in a for a in args):
                with self.lock:
                    self.seeding += 1
                    self.max_seeding = max(self.max_seeding, self.seeding)
                time.sleep(self.seed_delay)
                with self.lock:
                    self.seeding -= 1
                return ok()
            name = args[args.index("--name") + 1]
            self.env_files.append(Path(args[args.index("--env-file") + 1]).read_text(encoding="utf-8"))
            tid = next(a.split("=", 1)[1] for a in args if a.startswith("modstudio.task="))
            run_id = next(a.split("=", 1)[1] for a in args if a.startswith("modstudio.run="))
            if self.run == "fail":
                return err("docker: Cannot connect to the Docker daemon at unix:///var/run/docker.sock.", 125)
            self.add(name, tid, "running", 0, run_id)
            if self.run == "timeout_created":
                raise subprocess.TimeoutExpired(args, timeout)
            return ok("id-" + name + "\n")
        if cmd == "rm":
            self.containers.pop(args[-1], None)
            return ok()
        if cmd == "kill":
            c = self.containers.get(args[-1])
            if c:
                c["state"], c["exit"] = "exited", 143
            return ok()
        if cmd == "version":
            return ok("27.0") if self.daemon_up else err("daemon down")
        if cmd == "volume" and args[1] == "inspect":
            return err("no such volume")
        return ok()


@pytest.fixture()
def sup(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(f"MODSTUDIO_SUPERVISOR_TOKEN={'t' * 40}\nMODSTUDIO_HOST_DATA_DIR={tmp_path / 'data'}\nMODSTUDIO_MAX_CONCURRENCY=2\n"
                   f"MODSTUDIO_PROXY_KEY={'k' * 40}\nANTHROPIC_BASE_URL=https://relay.example\nANTHROPIC_AUTH_TOKEN=sk-real-provider-key\n"
                   "ANTHROPIC_MODEL=m\n", encoding="utf-8")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / ".supervisor-id").write_text("sup")
    fd = FakeDocker("sup")
    monkeypatch.setattr(rs, "docker", fd)
    s = rs.Supervisor(rs.Config(env))
    s.api = FakeApi()
    s.image_id = "sha256:img"
    s.proxy_ok = True
    s.fd = fd
    return s


def events_file(s, tid=TID) -> Path:
    p = s.cfg.data_dir / "tasks" / tid / "out" / "events.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def ev(seq, typ="phase", **data) -> bytes:
    return (json.dumps({"seq": seq, "ts": 1.0, "type": typ, "data": data}) + "\n").encode()


# ----------------------------------------------------------------------------- P0-1 bad event lines
def test_bad_event_lines_are_skipped_and_partial_tail_waits(sup, monkeypatch):
    monkeypatch.setattr(rs, "EVENT_READ_BYTES", 256)
    f = events_file(sup)
    oversized = b'{"seq": 99, "type": "x", "data": {"s": "' + b"a" * 400 + b'"}}\n'
    body = (ev(1) + b"null\n[1]\n\"str\"\n42\n\x80\x81 not utf-8\n{bad json\n" + b'{"seq": "x", "type": "a"}\n' + b'{"seq": true, "type": "a"}\n'
            + b'{"seq": -1, "type": "a"}\n' + ev(2) + oversized + ev(3))
    partial = b'{"seq": 4, "type": "p'
    f.write_bytes(body + partial)
    t = rs.Tracked(TID, "c", PID)
    caught_up = False
    for _ in range(10):  # the small read window needs several calls; none may raise
        caught_up = sup.forward_events(t)
        if t.offset >= len(body):
            break
    assert sup.api.posted() == [1, 2, 3]
    assert t.offset == len(body) and not caught_up  # waits at the start of the unfinished line
    assert t.invalid_lines == 10
    with open(f, "ab") as fh:  # the writer finishes the line
        fh.write(b'hase", "data": {}}\n')
    for _ in range(3):
        sup.forward_events(t)
    assert sup.api.posted() == [1, 2, 3, 4] and t.offset == f.stat().st_size
    # supervisor restart: offset 0, cursor from the web; nothing re-sent, no bad line blocks
    t2 = rs.Tracked(TID, "c", PID)
    t2.sent_seq = 4
    for _ in range(10):
        if sup.forward_events(t2):
            break
    assert sup.api.posted() == [1, 2, 3, 4] and t2.offset == f.stat().st_size
    # container killed mid-line: the fragment waits while running, is skipped (never guessed) once final
    with open(f, "ab") as fh:
        fh.write(b'{"seq": 5, "type": "agent_e')
    assert sup.forward_events(t2) is False
    for _ in range(3):
        sup.forward_events(t2, final=True)
    assert t2.offset == f.stat().st_size and t2.truncated_tail and 5 not in sup.api.posted()


def test_offset_only_moves_past_acknowledged_events(sup, monkeypatch):
    monkeypatch.setattr(rs, "EVENT_BATCH", 2)
    f = events_file(sup)
    f.write_bytes(b"".join(ev(i) for i in range(1, 6)))
    t = rs.Tracked(TID, "c", PID)
    sup.api.fail["/events"] = 0
    calls = {"n": 0}
    orig = sup.api.call

    def flaky(method, path, body=None, timeout=30):
        if path.endswith("/events"):
            calls["n"] += 1
            if calls["n"] == 2:
                raise urllib.error.URLError("web restarting")
        return orig(method, path, body, timeout)
    sup.api.call = flaky
    with pytest.raises(urllib.error.URLError):
        sup.forward_events(t)
    assert t.sent_seq == 2 and sup.api.posted() == [1, 2]  # second batch not acknowledged: not counted as sent
    assert sup.forward_events(t) is True
    assert sup.api.posted() == [1, 2, 3, 4, 5]  # no gap, no duplicate


def test_one_broken_task_does_not_stop_others_or_claims(sup):
    for tid, name in ((TID, "ca"), (TID2, "cb")):
        sup.fd.add(name, tid)
        sup.tracked[tid] = rs.Tracked(tid, name, PID, time.time() + 999, "1-x")
        sup.tracked[tid].started_acked = True
        events_file(sup, tid).write_bytes(ev(1) + ev(2))
    sup.api.hb_tasks = [{"id": TID, "event_cursor": 0}, {"id": TID2, "event_cursor": 0}]
    sup.api.fail[f"/tasks/{TID}/events"] = 10**6  # this task's uploads always fail
    sup.cfg.local_slots = 3
    sup.tick()
    assert sup.api.posted(TID2) == [1, 2]
    assert sup.api.paths("/claim"), "claims must continue while one task is broken"
    assert sup.progress["tick_at"] > 0


def test_outbox_resumes_after_garbage_and_cut_line(tmp_path):
    from runner.events import Outbox
    p = tmp_path / "events.jsonl"
    p.write_bytes(ev(1) + b"null\n\x80\x81\n" + ev(7) + b'{"seq": 8, "ty')
    out = Outbox(p)
    assert out.emit("phase", phase="x") == 8
    lines = p.read_bytes().split(b"\n")
    assert json.loads(lines[-2])["seq"] == 8 and lines[-3] == b'{"seq": 8, "ty'  # fragment kept on its own line


# ----------------------------------------------------------------------------- P0-2 docker query failures
@pytest.mark.parametrize("mode", ["fail", "timeout", "corrupt"])
def test_docker_ps_failure_never_finalizes_or_removes(sup, mode):
    sup.fd.add("ca", TID)
    t = rs.Tracked(TID, "ca", PID, time.time() + 999, "1-x")
    t.created -= 60
    t.started_acked = True
    sup.tracked[TID] = t
    sup.api.hb_tasks = [{"id": TID, "event_cursor": 0}, {"id": TID2, "event_cursor": 0, "container_name": "cb"}]
    sup.recent_claims[TID2] = 0
    sup.fd.ps = mode
    for _ in range(3):
        sup.last_hb = 0
        sup.tick()
    assert not sup.api.paths("/finished") and not [c for c in sup.fd.calls if c[0] == "rm"]
    assert TID in sup.tracked and "ca" in sup.fd.containers and not sup.docker_ok
    assert not sup.api.paths("/claim")  # no new work while Docker is in an unknown state


def test_finalize_needs_inspect_evidence(sup):
    t = rs.Tracked(TID, "ca", PID, time.time() + 999, "1-x")
    t.created -= 60
    sup.tracked[TID] = t
    sup.fd.add("ca", TID, "running")
    sup.fd.ps = "ok"
    hidden = sup.fd.containers.pop("ca")      # momentarily missing from the list...
    sup.fd.inspect = "fail"                   # ...and inspect cannot answer: keep everything
    sup.finalize(t)
    assert not sup.api.paths("/finished")
    sup.fd.inspect = "ok"
    sup.fd.containers["ca"] = hidden          # inspect says it still runs: keep it
    sup.finalize(t)
    assert not sup.api.paths("/finished") and TID in sup.tracked
    sup.fd.containers["ca"]["state"], sup.fd.containers["ca"]["exit"] = "exited", 0
    sup.finalize(t)
    (path, body), = sup.api.paths("/finished")
    assert body == {"exit_code": 0, "reason": "exited", "run_id": "1-x"} and TID not in sup.tracked
    t2 = rs.Tracked(TID2, "gone", PID, None, "1-y")
    sup.tracked[TID2] = t2
    sup.finalize(t2)                          # inspect: no such container -> finalized without an exit code
    assert sup.api.paths("/finished")[-1][1] == {"exit_code": None, "reason": "container_missing", "run_id": "1-y"}


def test_lost_task_needs_confirmation(sup):
    sup.api.hb_tasks = [{"id": TID2, "event_cursor": 0, "container_name": "cb", "state": "running"}]
    sup.recent_claims[TID2] = 0
    sup.fd.add("cb", "f" * 32)  # a container of that name exists but is not in our labelled list
    sup.reconcile(sup.api.hb_tasks and {"tasks": sup.api.hb_tasks}, {})
    assert not sup.api.paths("/finished")
    sup.fd.inspect = "fail"
    sup.fd.containers.clear()
    sup.reconcile({"tasks": sup.api.hb_tasks}, {})
    assert not sup.api.paths("/finished")
    sup.fd.inspect = "ok"
    sup.reconcile({"tasks": sup.api.hb_tasks}, {})
    assert sup.api.paths("/finished")[-1][1]["reason"] == "container_lost"


# ----------------------------------------------------------------------------- P1-1 / P1-2 launches
def claim_spec(tid=TID, attempt=1):
    return {"task_id": tid, "project_id": PID, "profile_id": "forge-1.20.1", "deadline": time.time() + 999, "attempt": attempt}


def run_ticks(s, n=1):
    for _ in range(n):
        s.last_hb = 0
        s.tick()
        for p in list(s.pending.values()):
            p.thread.join(5)
    s.collect_launches()


def test_started_notification_failure_does_not_end_the_task(sup):
    sup.api.claims = [claim_spec()]
    sup.api.fail["/started"] = 2
    run_ticks(sup, 1)
    assert TID in sup.tracked and not sup.tracked[TID].started_acked
    assert not sup.api.paths("/finished")          # the container is not reported as failed
    sup.api.hb_tasks = [{"id": TID, "event_cursor": 0, "state": "dispatched"}]
    run_ticks(sup, 2)
    assert sup.tracked[TID].started_acked and sup.api.paths("/started")
    # the web later ends the task (e.g. an admin marks it interrupted): the container must not run on unmanaged
    rs.INACTIVE_GRACE_S, old = 0, rs.INACTIVE_GRACE_S
    try:
        sup.api.hb_tasks = []
        run_ticks(sup, 2)
    finally:
        rs.INACTIVE_GRACE_S = old
    assert ("kill", "--signal", "TERM", "ms-task-aaaaaaaaaaaa-1") in sup.fd.calls
    assert sup.tracked.get(TID) is None or sup.tracked[TID].kill_reason == "inactive_on_web"


def test_docker_run_failure_releases_and_pauses_instead_of_draining_the_queue(sup):
    sup.fd.run = "fail"
    sup.fd.daemon_up = False
    sup.api.claims = [claim_spec(TID), claim_spec(TID2)]
    run_ticks(sup, 1)
    assert sup.api.paths("/release") and not sup.api.paths("/finished")
    assert sup.claim_paused_until > time.time()
    claims_before = len(sup.api.paths("/claim"))
    run_ticks(sup, 3)
    assert len(sup.api.paths("/claim")) == claims_before  # paused: the second task stays queued
    sup.claim_paused_until = 0                             # pause over, but Docker still down: probe, no claim
    run_ticks(sup, 1)
    assert len(sup.api.paths("/claim")) == claims_before and sup.claim_paused_until > time.time()
    sup.fd.run, sup.fd.daemon_up, sup.claim_paused_until = "ok", True, 0
    run_ticks(sup, 1)
    assert TID2 in sup.tracked and sup.start_backoff == 0


def test_docker_run_timeout_after_create_adopts_instead_of_duplicating(sup):
    sup.fd.run = "timeout_created"
    sup.api.claims = [claim_spec()]
    run_ticks(sup, 1)
    assert TID in sup.tracked and len([c for c in sup.fd.calls if c[0] == "run"]) == 1
    assert not sup.api.paths("/release")


# ----------------------------------------------------------------------------- P1-3 final drain
def test_finalize_drains_everything_before_reporting(sup, monkeypatch):
    monkeypatch.setattr(rs, "EVENT_READ_BYTES", 64 * 1024)
    f = events_file(sup)
    f.write_bytes(b"".join(ev(i, "agent.tool_result", content="x" * 150) for i in range(1, 2001)) + ev(2001, "agent_end", usage={"input_tokens": 5}))
    sup.fd.add("ca", TID, "exited", 0)
    t = rs.Tracked(TID, "ca", PID, None, "1-x")
    sup.tracked[TID] = t
    sup.api.fail["/finished"] = 1   # the final report fails once: container kept, nothing duplicated
    sup.finalize(t)
    assert "ca" in sup.fd.containers and TID in sup.tracked
    sup.finalize(t)
    posted = sup.api.posted()
    assert posted == list(range(1, 2002))  # complete, in order, once
    order = [p for p, _ in sup.api.calls]
    assert order.index(f"/internal/tasks/{TID}/finished") > max(i for i, p in enumerate(order) if p.endswith("/events"))
    assert "ca" not in sup.fd.containers and TID not in sup.tracked


# ----------------------------------------------------------------------------- P1-4 seeding off the loop
def test_seed_runs_in_background_and_once_per_cache(sup, tmp_path):
    sup.cfg.cache_volumes = True
    seed = sup.cfg.data_dir / "shared" / "gradle-seed" / "forge-1.20.1"
    seed.mkdir(parents=True)
    sup.fd.seed_delay = 1.5
    sup.api.claims = [claim_spec()]
    t0 = time.monotonic()
    sup.last_hb = 0
    sup.tick()
    assert time.monotonic() - t0 < 1.0 and TID in sup.pending  # the loop did not wait for the seed
    sup.last_hb = 0
    sup.tick()                                                 # heartbeat/reconcile go on meanwhile
    assert len(sup.api.paths("/heartbeat")) == 2
    sup.pending[TID].thread.join(5)
    sup.collect_launches()
    assert TID in sup.tracked
    th = [threading.Thread(target=sup.seed_cache, args=("ms-gradle-x:/cache/gradle", "forge-1.20.1")) for _ in range(3)]
    sup.fd.seed_delay = 0.3
    for x in th:
        x.start()
    for x in th:
        x.join()
    assert sup.fd.max_seeding == 1  # the same cache is never seeded concurrently


# ----------------------------------------------------------------------------- web side: run ownership, release
def _client_task(client, login):
    from test_control_api import claim, create_project
    s = login()
    p = create_project(s, mod_id="stab" + os.urandom(3).hex(), rid="req-" + os.urandom(6).hex())
    task = claim(client)
    return s, p, task


def test_stale_result_of_another_run_is_never_success(client, app, login):
    from conftest import SUP
    s, p, task = _client_task(client, login)
    out = app.state.layout.task_out(task["task_id"])
    out.mkdir(parents=True, exist_ok=True)
    (out / "result.json").write_text(json.dumps({"status": "succeeded", "run_id": "1-old"}))
    r = client.post(f"/internal/tasks/{task['task_id']}/finished", json={"exit_code": 0, "reason": "exited", "run_id": "2-new"}, headers=SUP)
    assert r.json()["state"] == "interrupted"
    t = s.get(f"/api/tasks/{task['task_id']}").json()
    assert "another run" in (t.get("exit_reason") or "")
    again = client.post(f"/internal/tasks/{task['task_id']}/finished", json={"exit_code": 0, "reason": "exited", "run_id": "2-new"}, headers=SUP)
    assert again.json()["state"] == "interrupted"  # idempotent


def test_result_of_this_run_counts_and_started_on_finished_task_is_harmless(client, app, login):
    from conftest import SUP
    s, p, task = _client_task(client, login)
    tid = task["task_id"]
    assert client.post(f"/internal/tasks/{tid}/started", json={"container_id": "x", "container_name": "n", "run_id": "1-a"}, headers=SUP).json()["state"] == "running"
    out = app.state.layout.task_out(tid)
    (out / "result.json").write_text(json.dumps({"status": "build_failed", "reason": "x", "run_id": "1-a"}))
    assert client.post(f"/internal/tasks/{tid}/finished", json={"exit_code": 0, "reason": "exited", "run_id": "1-a"}, headers=SUP).json()["state"] == "failed"
    r = client.post(f"/internal/tasks/{tid}/started", json={"container_id": "y", "container_name": "n2"}, headers=SUP).json()
    assert r["state"] == "failed"  # a late duplicate never revives the task


def test_release_requeues_then_gives_up_after_three_attempts(client, app, login):
    from conftest import SUP
    from test_control_api import claim
    s, p, task = _client_task(client, login)
    tid = task["task_id"]
    for attempt in (1, 2):
        r = client.post(f"/internal/tasks/{tid}/release", json={"supervisor_id": "sup-test"}, headers=SUP).json()
        assert r == {"state": "queued", "released": True}
        assert claim(client)["task_id"] == tid
    r = client.post(f"/internal/tasks/{tid}/release", json={"supervisor_id": "sup-test"}, headers=SUP).json()
    assert r["state"] == "interrupted" and not r["released"]
    assert client.post(f"/internal/tasks/{tid}/release", json={"supervisor_id": "sup-test"}, headers=SUP).json()["released"] is False


# ----------------------------------------------------------------------------- P0-3 / P1-5 runner endings
@pytest.fixture()
def bare_runner(tmp_path, monkeypatch):
    from runner import task as task_mod
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "mcp-tools.json").write_text(json.dumps({"minecraft-dev": {"tools": [], "game_test": {"available": False, "present": [], "reason": "x"}}}))
    for k, v in (("SEED", seed), ("PROFILES_DIR", ROOT / "profiles"), ("MCP_CONFIG", ROOT / "config" / "mcp.json"),
                 ("TASK_OUT", tmp_path / "out"), ("TASK_IN", tmp_path / "in"), ("WS", tmp_path / "ws")):
        monkeypatch.setattr(task_mod, k, v)
    (tmp_path / "in").mkdir()
    (tmp_path / "ws").mkdir()
    monkeypatch.setitem(task_mod._TERM, "at", None)
    monkeypatch.setenv("MODSTUDIO_RUN_ID", "1-test")

    def make(**kw):
        r = task_mod.Runner({"task_id": "t" * 32, "project_id": "p" * 32, "kind": "develop", "prompt": "x", "profile_id": "forge-1.20.1",
                             "mod": {"mod_id": "orepro"}, "limits": {"task_timeout_s": 7200}, **kw})
        r.kill_strays = lambda: 0
        return r
    return task_mod, make, tmp_path


def result_of(tmp_path):
    return json.loads((tmp_path / "out" / "result.json").read_text(encoding="utf-8"))


def test_corrupt_project_json_is_reported_as_project_config_error(bare_runner):
    task_mod, make, tmp = bare_runner
    (tmp / "ws" / ".modstudio").mkdir()
    (tmp / "ws" / ".modstudio" / "project.json").write_text("{broken", encoding="utf-8")
    make().run()
    r = result_of(tmp)
    assert r["status"] == "init_failed" and "project.json" in r["reason"] and r["run_id"] == "1-test"
    assert not list((tmp / "out").glob(".*.tmp"))  # atomic write leaves no temporary file


def test_setup_step_exception_keeps_stage_and_traceback(bare_runner, monkeypatch):
    task_mod, make, tmp = bare_runner
    r = make()
    r.prepare_workspace = lambda: setattr(r, "project", {"mod_id": "orepro"})
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sk-very-secret-value")

    def boom():
        raise RuntimeError("Xvfb failed with key sk-very-secret-value")
    r.start_desktop = boom
    r.run()
    res = result_of(tmp)
    assert res["status"] == "runner_error" and res["error"]["stage"] == "start_desktop"
    assert "RuntimeError" in res["error"]["traceback"] and "sk-very-secret-value" not in json.dumps(res)


def test_broken_task_json_still_leaves_a_result(bare_runner):
    task_mod, make, tmp = bare_runner
    (tmp / "in" / "task.json").write_text("[1, 2", encoding="utf-8")
    assert task_mod.main() == 1
    res = result_of(tmp)
    assert res["status"] == "runner_error" and res["error"]["stage"] == "runner_setup"


@pytest.mark.parametrize("cause,expected", [("term", "terminated"), ("cancel", "cancelled"), ("deadline", "timed_out")])
def test_sigterm_finishes_with_the_right_status(bare_runner, monkeypatch, cause, expected):
    task_mod, make, tmp = bare_runner
    r = make()
    r.prepare_workspace = lambda: setattr(r, "project", {"mod_id": "orepro"})
    r.start_desktop = lambda: None
    monkeypatch.setattr(task_mod.devguide, "write", lambda *a, **k: None)
    monkeypatch.setattr(task_mod.devguide, "render", lambda *a, **k: "")

    def claude(prompt, purpose):  # the signal arrives while Claude runs; run_claude stops on cancelled()
        task_mod._sigterm(15, None)
        if cause == "cancel":
            (tmp / "in" / "cancel").write_text("x")
        if cause == "deadline":
            r.deadline = time.time() - 1
        r.check_stop()
    r.claude_with_session_recovery = claude
    r.run()
    assert result_of(tmp)["status"] == expected


# ----------------------------------------------------------------------------- P0-4 build classification
def _fake_build(monkeypatch, tmp_path, logs):
    from runner import build as b
    from msshared.profiles import load_profiles
    rcs = [rc for rc, _ in logs]
    texts = [t for _, t in logs]

    def fake_gradle(cmd, ws, jdk, log_path, commit, started, timeout_s, should_cancel, append=False, use_ro_cache=False):
        with open(log_path, "a" if append else "w", encoding="utf-8") as f:
            f.write(texts.pop(0))
        return rcs.pop(0), ""
    monkeypatch.setattr(b, "_gradle", fake_gradle)
    monkeypatch.setattr(b, "snapshot", lambda ws, msg: ("c" * 40, "t" * 40))
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    (ws / "gradlew").write_text("#!/bin/sh\n")
    (ws / "gradle.properties").write_text("mod_version=0.1.0\n")
    return b.run_build(ws, load_profiles(ROOT / "profiles")["forge-1.20.1"], "orepro", tmp_path / "bout", 1, 600)


NET = "> Could not GET 'https://maven.example/x.pom'\nConnect timed out\nBUILD FAILED\n"
COMPILE = "Main.java:3: error: ';' expected\nBUILD FAILED\n"


def test_network_then_compile_error_goes_to_repair(monkeypatch, tmp_path):
    r = _fake_build(monkeypatch, tmp_path, [(1, NET), (1, COMPILE)])
    assert r.failure == "gradle" and r.network_retries == 1 and "';' expected" in r.error_summary
    assert [x["network_error"] for x in r.tries] == [True, False]
    assert "Could not GET" in Path(r.log_path).read_text(encoding="utf-8")  # the full log keeps both runs


def test_network_twice_is_environment(monkeypatch, tmp_path):
    r = _fake_build(monkeypatch, tmp_path, [(1, NET), (1, NET)])
    assert r.failure == "environment" and r.network_retries == 1


def test_network_then_success_is_not_a_network_failure(monkeypatch, tmp_path):
    r = _fake_build(monkeypatch, tmp_path, [(1, NET), (0, "BUILD SUCCESSFUL\n")])
    assert r.failure not in ("environment", "gradle") and r.network_retries == 1 and r.exit_code == 0


def test_compile_error_alone_is_not_retried(monkeypatch, tmp_path):
    r = _fake_build(monkeypatch, tmp_path, [(1, COMPILE)])
    assert r.failure == "gradle" and r.network_retries == 0 and len(r.tries) == 1


# ----------------------------------------------------------------------------- P1-7 metadata shapes
def _jar(tmp_path, name, files):
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        z.writestr("com/x/A.class", b"\xca\xfe\xba\xbe\x00\x00\x00\x3d" + b"Lnet/minecraftforge/fml/common/Mod;orepro")
        for k, v in files.items():
            z.writestr(k, v)
    return p


@pytest.mark.parametrize("profile_id,meta_path,content,needle", [
    ("forge-1.20.1", "META-INF/mods.toml", 'mods = ["oops"]\n', "非表条目"),
    ("forge-1.20.1", "META-INF/mods.toml", 'mods = "x"\n', "没有 [[mods]]"),
    ("forge-1.20.1", "META-INF/mods.toml", '[[mods]]\nmodId = "orepro"\nversion = "0.1.0"\n\nmods2 = 1\n', "缺少对"),
    ("forge-1.20.1", "META-INF/mods.toml", 'dependencies = [1, 2]\n[[mods]]\nmodId = "orepro"\nversion = "0.1.0"\n', "dependencies 结构错误"),
    ("fabric-1.20.1", "fabric.mod.json", '["oops"]', "顶层必须是对象"),
    ("fabric-1.20.1", "fabric.mod.json", '{"id": "orepro", "version": "0.1.0", "depends": ["minecraft"]}', "depends 必须是对象"),
    ("fabric-1.20.1", "fabric.mod.json", '{"id": "orepro", "version": "1", "depends": {"fabricloader": "*", "minecraft": "*"}, "entrypoints": [1]}', "entrypoints 必须是对象"),
])
def test_malformed_metadata_is_a_clear_validation_failure(tmp_path, profile_id, meta_path, content, needle):
    from msshared import jarcheck
    from msshared.profiles import load_profiles
    r = jarcheck.inspect_jar(_jar(tmp_path, "m.jar", {meta_path: content}), load_profiles(ROOT / "profiles")[profile_id], "orepro")
    assert r["ok"] is False and any(needle in e for e in r["errors"]), r["errors"]


def test_web_build_record_with_malformed_metadata_is_rejected_not_500(client, app, login):
    from conftest import SUP
    from test_control_api import ev as cev, send
    s, p, task = _client_task(client, login)
    tid = task["task_id"]
    out = app.state.layout.task_out(tid) / "builds" / "1"
    out.mkdir(parents=True, exist_ok=True)
    jar = _jar(out, "orepro-0.1.0.jar", {"META-INF/mods.toml": 'mods = ["oops"]\n'})
    send(client, tid, cev(1, "build_candidate", attempt=1, jar=str(jar), jar_name=jar.name, commit="a" * 40, tree="b" * 40, sha256="x"))
    b = s.get(f"/api/projects/{p['project_id']}/builds").json()["builds"]
    assert b and b[0]["status"] == "rejected"


# ----------------------------------------------------------------------------- P1-6 reader thread failures (POSIX)
posix = pytest.mark.skipif(os.name != "posix", reason="process groups and signals: run in the Linux container")

CHATTY = ("import json,sys\n"
          "for i in range(20000):\n"
          "    sys.stdout.write(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':'x'*200}]}})+'\\n')\n"
          "    sys.stderr.write('e'*200+'\\n')\n"
          "import time; time.sleep(120)\n")


@posix
def test_event_write_failure_stops_claude_promptly(monkeypatch, tmp_path):
    from runner import claude_run
    monkeypatch.setattr(claude_run, "build_argv", lambda **kw: [sys.executable, "-c", CHATTY])

    def failing(ev):
        raise OSError(28, "No space left on device")
    t0 = time.monotonic()
    r = claude_run.run_claude("hi", cwd=str(tmp_path), resume=None, timeout_s=300, on_event=failing,
                              stderr_log=str(tmp_path / "nope" / "stderr.log"))
    assert time.monotonic() - t0 < 30, "must not wait for the phase timeout"
    assert r.outcome == "runner_error" and "No space left" in r.detail


@posix
def test_unwritable_stderr_log_does_not_block_claude(monkeypatch, tmp_path):
    from runner import claude_run
    script = CHATTY.replace("import time; time.sleep(120)\n", "")
    monkeypatch.setattr(claude_run, "build_argv", lambda **kw: [sys.executable, "-c", script])
    seen = []
    r = claude_run.run_claude("hi", cwd=str(tmp_path), resume=None, timeout_s=120, on_event=seen.append,
                              stderr_log="/proc/self/forbidden.log")
    assert r.outcome != "timeout" and r.exit_code == 0 and len(seen) >= 1000


@posix
def test_real_sigterm_writes_result(tmp_path):
    """A real SIGTERM to a runner process: result.json with status 'terminated' and a cleanly ended child."""
    script = tmp_path / "drive.py"
    script.write_text(f"""
import json, os, sys, time
sys.path.insert(0, {str(ROOT)!r})
from pathlib import Path
from runner import task as task_mod, claude_run
tmp = Path({str(tmp_path)!r})
for k, v in (("TASK_OUT", tmp / "out"), ("TASK_IN", tmp / "in"), ("WS", tmp / "ws"), ("PROFILES_DIR", Path({str(ROOT / 'profiles')!r})),
             ("MCP_CONFIG", Path({str(ROOT / 'config' / 'mcp.json')!r})), ("SEED", tmp / "seed")):
    setattr(task_mod, k, v)
for d in ("in", "ws", "seed"): (tmp / d).mkdir(exist_ok=True)
(tmp / "seed" / "mcp-tools.json").write_text(json.dumps({{"minecraft-dev": {{"tools": [], "game_test": {{"available": False, "present": [], "reason": "x"}}}}}}))
(tmp / "in" / "task.json").write_text(json.dumps({{"task_id": "t"*32, "project_id": "p"*32, "kind": "develop", "prompt": "x",
    "profile_id": "forge-1.20.1", "mod": {{"mod_id": "orepro"}}, "limits": {{"task_timeout_s": 7200}}}}))
claude_run.build_argv = lambda **kw: [sys.executable, "-c", "import time; print('{{}}', flush=True); time.sleep(600)"]
task_mod.Runner.prepare_workspace = lambda self: setattr(self, "project", {{"mod_id": "orepro"}})
task_mod.Runner.start_desktop = lambda self: None
task_mod.Runner.kill_strays = lambda self: 0
task_mod.devguide.write = lambda *a, **k: None
task_mod.devguide.render = lambda *a, **k: ""
print("ready", flush=True)
sys.exit(task_mod.main())
""")
    p = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "ready"
    time.sleep(3)  # Claude stand-in is running
    p.terminate()  # SIGTERM, like docker kill --signal TERM
    assert p.wait(timeout=40) == 0
    res = json.loads((tmp_path / "out" / "result.json").read_text())
    assert res["status"] == "terminated"


def test_admin_health_tells_alive_from_progressing(client, login, app):
    from conftest import SUP
    a = login("root", admin=True)
    now = time.time()
    for sid, tick in (("sup-ok", now), ("sup-stuck", now - 600)):
        client.post("/internal/supervisor/heartbeat", json={"supervisor_id": sid, "info": {"progress": {"tick_at": tick, "docker_ok": True}}}, headers=SUP)
    sups = {x["id"]: x for x in a.get("/api/admin/health").json()["scheduler"]["supervisors"]}
    assert sups["sup-ok"]["online"] and sups["sup-ok"]["progressing"] is True
    assert sups["sup-stuck"]["online"] and sups["sup-stuck"]["progressing"] is False
