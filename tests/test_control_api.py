import json
import os
import shutil
import time

import pytest

from conftest import SUP, make_forge_jar
from modstudio import db


def create_project(s, mod_id="orepro", rid="req-create-1", profile="forge-1.20.1"):
    r = s.post("/api/projects", json={"name": "Ore Pro", "mod_id": mod_id, "profile_id": profile,
                                      "requirements": "做一台矿石加工机", "client_request_id": rid})
    assert r.status_code == 200, r.text
    return r.json()


def claim(client):
    r = client.post("/internal/supervisor/claim", json={"supervisor_id": "sup-test"}, headers=SUP)
    assert r.status_code == 200, r.text
    return r.json()["task"]


def send(client, tid, *events):
    r = client.post(f"/internal/tasks/{tid}/events", json={"events": list(events)}, headers=SUP)
    assert r.status_code == 200, r.text
    return r.json()["cursor"]


def ev(seq, typ, **data):
    return {"seq": seq, "ts": time.time(), "type": typ, "data": data}


def put_candidate(app, tid, attempt=1, **jar_kw):
    out = app.state.layout.task_out(tid) / "builds" / str(attempt)
    out.mkdir(parents=True, exist_ok=True)
    jar = make_forge_jar(out / "orepro-0.1.0.jar", **jar_kw)
    (out / "build.log").write_text("BUILD SUCCESSFUL\n")
    from msshared.jarcheck import sha256_file
    return {"attempt": attempt, "jar": str(jar), "jar_name": jar.name, "commit": "a" * 40, "tree": "b" * 40, "sha256": sha256_file(jar)}


def test_requires_login_and_csrf(client, login):
    assert client.get("/api/projects").status_code == 401
    s = login("alice")
    r = client.post("/api/projects", json={})  # no CSRF header
    assert r.status_code == 403
    assert s.get("/api/projects").status_code == 200


def test_login_throttling(client, login):
    login("bob")
    client.cookies.clear()
    for _ in range(8):
        assert client.post("/api/auth/login", json={"username": "bob", "password": "wrong-password"}).status_code == 401
    assert client.post("/api/auth/login", json={"username": "bob", "password": "pw-bob-12345"}).status_code == 429


def test_unknown_or_unavailable_profile_rejected(client, login):
    s = login()
    r = s.post("/api/projects", json={"name": "x", "mod_id": "abc", "profile_id": "forge-1.12.2", "requirements": "x", "client_request_id": "rid-xxxxxxx"})
    assert r.status_code == 400
    r = s.post("/api/projects", json={"name": "x", "mod_id": "Bad-Id", "profile_id": "forge-1.20.1", "requirements": "x", "client_request_id": "rid-yyyyyyy"})
    assert r.status_code == 400


def test_idempotent_create_and_single_active_task(client, login):
    s = login()
    a = create_project(s)
    b = create_project(s)  # network retry with the same client_request_id
    assert a["project_id"] == b["project_id"] and a["task_id"] == b["task_id"] and b["duplicate"]
    pid = a["project_id"]
    r = s.post(f"/api/projects/{pid}/tasks", json={"prompt": "more", "client_request_id": "rid-second-1"})
    assert r.status_code == 409  # one active task per project (DB unique index)
    assert db.one("SELECT COUNT(*) n FROM tasks WHERE project_id=?", (pid,))["n"] == 1


def test_cross_account_access_is_denied(client, app, login):
    s = login("alice")
    p = create_project(s)
    pid, tid = p["project_id"], p["task_id"]
    mallory = login("mallory")
    for url in (f"/api/projects/{pid}", f"/api/projects/{pid}/messages", f"/api/projects/{pid}/builds", f"/api/projects/{pid}/assets",
                f"/api/projects/{pid}/export", f"/api/projects/{pid}/uploads", f"/api/tasks/{tid}", f"/api/tasks/{tid}/events",
                f"/api/tasks/{tid}/stream", f"/api/projects/{pid}/assets/file?path=src/main/resources/assets/orepro/textures/a.png"):
        assert mallory.get(url).status_code in (404, 400), url
    assert mallory.post(f"/api/tasks/{tid}/cancel").status_code == 404
    assert mallory.post(f"/api/projects/{pid}/tasks", json={"prompt": "x", "client_request_id": "rid-mallory-1"}).status_code == 404


def test_upload_validation(client, login):
    s = login()
    pid = create_project(s)["project_id"]
    up = lambda name, data: s.post(f"/api/projects/{pid}/uploads", files={"file": (name, data, "text/plain")})
    r = up("../../etc/latest.log", "[12:00:00] [main/INFO]: Loading\n[12:00:01] [main/ERROR]: java.lang.NullPointerException\n".encode())
    assert r.status_code == 200 and r.json()["display_name"] == "latest.log" and r.json()["kind"] == "latest_log"
    row = db.one("SELECT stored_name FROM uploads WHERE id=?", (r.json()["id"],))
    assert row["stored_name"] == r.json()["id"] + ".log"
    assert up("crash.txt", "---- Minecraft Crash Report ----\n// Oops\n".encode("gb18030")).json()["kind"] == "crash_report"
    assert up("gbk.log", "游戏崩溃了，错误信息如下：空指针".encode("gbk")).json()["encoding"] == "gb18030"
    assert up("bin.log", b"\x00\x01\x02binary" * 10).status_code == 400
    assert up("big.log", b"a" * (5 * 1024 * 1024 + 10)).status_code == 413
    assert up("empty.log", b"").status_code == 400
    r = s.get(f"/api/uploads/{r.json()['id']}/text")
    assert r.status_code == 200 and "NullPointerException" in r.text and r.headers["x-content-type-options"] == "nosniff"


def test_asset_preview_confinement(client, app, login, tmp_path):
    s = login()
    pid = create_project(s)["project_id"]
    ws = app.state.layout.project_dir(pid, "workspace")
    tex = ws / "src/main/resources/assets/orepro/textures/block"
    tex.mkdir(parents=True)
    from PIL import Image
    Image.new("RGBA", (16, 16), (255, 0, 0, 255)).save(tex / "machine.png")
    lst = s.get(f"/api/projects/{pid}/assets").json()
    assert [a["name"] for a in lst] == ["machine"] and lst[0]["width"] == 16
    ok = s.get(f"/api/projects/{pid}/assets/file", params={"path": lst[0]["path"]})
    assert ok.status_code == 200 and ok.headers["content-type"] == "image/png" and "sandbox" in ok.headers["content-security-policy"]
    for bad in ("../../../../etc/passwd", "/etc/passwd", "src/main/resources/assets/orepro/textures/../../../../../../x.png",
                "src/main/resources/assets/orepro/textures/block/MACHINE.png"):
        assert s.get(f"/api/projects/{pid}/assets/file", params={"path": bad}).status_code in (400, 404), bad
    outside = tmp_path / "secret.png"
    Image.new("RGBA", (1, 1)).save(outside)
    try:
        os.symlink(outside, tex / "link.png")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    assert s.get(f"/api/projects/{pid}/assets/file", params={"path": "src/main/resources/assets/orepro/textures/block/link.png"}).status_code == 404


def test_internal_api_requires_token(client):
    assert client.post("/internal/supervisor/claim", json={"supervisor_id": "x"}).status_code == 401
    assert client.post("/internal/supervisor/claim", json={"supervisor_id": "x"}, headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_full_task_lifecycle_and_idempotent_publish(client, app, login):
    s = login()
    p = create_project(s)
    pid, tid = p["project_id"], p["task_id"]
    t = claim(client)
    assert t["task_id"] == tid
    assert claim(client) is None  # global concurrency = 1
    spec = json.loads((app.state.layout.task_in(tid) / "task.json").read_text(encoding="utf-8"))
    assert spec["mod"]["mod_id"] == "orepro" and spec["profile_id"] == "forge-1.20.1" and spec["limits"]["max_repair_rounds"] == 3
    assert "MODSTUDIO_SUPERVISOR_TOKEN" not in json.dumps(spec)
    client.post(f"/internal/tasks/{tid}/started", json={"container_id": "c1", "container_name": "ms-task-x"}, headers=SUP)
    sid = "11111111-2222-3333-4444-555555555555"
    batch = [ev(1, "phase", phase="building", detail="b"),
             ev(2, "agent_end", purpose="develop", outcome="ok", session_id=sid, transcript_persisted=True, permission_mode="bypassPermissions", permission_denials=[]),
             ev(3, "assistant_message", text="已完成 **矿石机**", purpose="develop"),
             ev(4, "build_result", attempt=1, ok=True, duration_s=3.0, jdk=17, commit="a" * 40),
             ev(5, "build_candidate", **put_candidate(app, tid)),
             ev(6, "game_test_result", attempt=1, status="blocked", reason="MCP 无游戏测试工具", calls=[])]
    assert send(client, tid, *batch) == 6
    assert send(client, tid, *batch) == 6  # duplicate delivery after a supervisor retry
    assert db.one("SELECT COUNT(*) n FROM builds WHERE task_id=?", (tid,))["n"] == 1
    assert db.one("SELECT COUNT(*) n FROM messages WHERE task_id=? AND role='assistant'", (tid,))["n"] == 1
    assert db.one("SELECT state FROM tasks WHERE id=?", (tid,))["state"] == "building"
    assert db.one("SELECT claude_session_id FROM projects WHERE id=?", (pid,))["claude_session_id"] == sid
    send(client, tid, ev(7, "task_result", status="built_untested", reason="游戏测试 blocked", session_id=sid))
    assert client.post(f"/internal/tasks/{tid}/finished", json={"exit_code": 0, "reason": "exited"}, headers=SUP).json()["state"] == "built_untested"
    # Late/duplicate events and finish calls never move a terminal task backwards.
    send(client, tid, ev(8, "phase", phase="testing"))
    assert client.post(f"/internal/tasks/{tid}/finished", json={"exit_code": 1, "reason": "exited"}, headers=SUP).json()["state"] == "built_untested"
    proj = db.one("SELECT latest_build_id, latest_verified_build_id FROM projects WHERE id=?", (pid,))
    assert proj["latest_build_id"] and proj["latest_verified_build_id"] is None  # untested build is never "verified latest"
    builds = s.get(f"/api/projects/{pid}/builds").json()["builds"]
    assert builds[0]["status"] == "candidate" and builds[0]["test_status"] == "blocked" and builds[0]["downloadable"]
    dl = s.get(f"/api/builds/{builds[0]['id']}/download")
    import hashlib
    assert dl.status_code == 200 and hashlib.sha256(dl.content).hexdigest() == builds[0]["sha256"] == dl.headers["x-artifact-sha256"]
    # chat separates roles
    roles = [m["role"] for m in s.get(f"/api/projects/{pid}/messages").json()]
    assert roles[0] == "user" and "assistant" in roles and "build" in roles and roles[-1] == "platform"


def test_verified_only_after_passed_test_and_old_builds_kept(client, app, login):
    s = login()
    p = create_project(s)
    pid, tid = p["project_id"], p["task_id"]
    claim(client)
    send(client, tid, ev(1, "build_candidate", **put_candidate(app, tid)),
         ev(2, "game_test_result", attempt=1, status="passed", reason="ok", calls=[{"tool": "t", "text": "{\"passed\":true}"}]),
         ev(3, "task_result", status="succeeded", reason="ok"))
    client.post(f"/internal/tasks/{tid}/finished", json={"exit_code": 0}, headers=SUP)
    first = db.one("SELECT id, status FROM builds WHERE task_id=?", (tid,))
    assert first["status"] == "verified"
    assert db.one("SELECT latest_verified_build_id FROM projects WHERE id=?", (pid,))[0] == first["id"]
    # Second task claims success, but its test failed -> must not replace the verified build.
    r = s.post(f"/api/projects/{pid}/tasks", json={"prompt": "改颜色", "client_request_id": "rid-second-2"})
    tid2 = r.json()["task_id"]
    claim(client)
    send(client, tid2, ev(1, "build_candidate", **put_candidate(app, tid2)),
         ev(2, "game_test_result", attempt=1, status="failed", reason="crash", calls=[{"tool": "t", "text": "crash"}]),
         ev(3, "task_result", status="succeeded", reason="lying runner"))
    assert client.post(f"/internal/tasks/{tid2}/finished", json={"exit_code": 0}, headers=SUP).json()["state"] == "built_untested"
    assert db.one("SELECT latest_verified_build_id FROM projects WHERE id=?", (pid,))[0] == first["id"]
    b2 = db.one("SELECT id, status FROM builds WHERE task_id=?", (tid2,))
    assert b2["status"] == "test_failed"
    assert s.get(f"/api/builds/{first['id']}/download").status_code == 200  # old JAR stays downloadable


def test_control_side_revalidation_rejects_bad_or_escaping_candidates(client, app, login, tmp_path):
    s = login()
    p = create_project(s)
    pid, tid = p["project_id"], p["task_id"]
    claim(client)
    cand = put_candidate(app, tid, mod_id="someoneelse")
    send(client, tid, ev(1, "build_candidate", **cand))
    assert db.one("SELECT status FROM builds WHERE task_id=?", (tid,))["status"] == "rejected"
    outside = make_forge_jar(tmp_path / "outside.jar")
    send(client, tid, ev(2, "build_candidate", attempt=2, jar_name="../../../../" + outside.name, commit="c" * 40, sha256="x"))
    rows = db.query("SELECT status, stored_path FROM builds WHERE task_id=? ORDER BY attempt", (tid,))
    assert [r["status"] for r in rows] == ["rejected", "rejected"] and all(not r["stored_path"] for r in rows)
    bid = db.one("SELECT id FROM builds WHERE task_id=? AND attempt=1", (tid,))["id"]
    assert s.get(f"/api/builds/{bid}/download").status_code == 404


def test_lost_container_becomes_interrupted_and_lock_released(client, app, login):
    s = login()
    p = create_project(s)
    pid, tid = p["project_id"], p["task_id"]
    claim(client)
    assert client.post(f"/internal/tasks/{tid}/finished", json={"exit_code": None, "reason": "container_lost"}, headers=SUP).json()["state"] == "interrupted"
    r = s.post(f"/api/projects/{pid}/tasks", json={"prompt": "继续", "client_request_id": "rid-after-crash"})
    assert r.status_code == 200  # project lock released, user can continue


def test_cancel_queued_and_running(client, app, login):
    s = login()
    p = create_project(s)
    pid, tid = p["project_id"], p["task_id"]
    assert s.post(f"/api/tasks/{tid}/cancel").json()["state"] == "cancelled"
    assert claim(client) is None
    t2 = s.post(f"/api/projects/{pid}/tasks", json={"prompt": "again", "client_request_id": "rid-again-01"}).json()["task_id"]
    claim(client)
    assert s.post(f"/api/tasks/{t2}/cancel").json()["state"] == "cancelling"
    hb = client.post("/internal/supervisor/heartbeat", json={"supervisor_id": "sup-test", "containers": []}, headers=SUP).json()
    assert any(t["id"] == t2 and t["cancel_requested"] for t in hb["tasks"])
    send(client, t2, ev(1, "task_result", status="cancelled", reason="用户取消"))
    assert client.post(f"/internal/tasks/{t2}/finished", json={"exit_code": 0, "reason": "cancelled"}, headers=SUP).json()["state"] == "cancelled"


def test_sse_replays_from_last_event_id(client, app, login):
    s = login()
    p = create_project(s)
    tid = p["task_id"]
    claim(client)
    send(client, tid, *[ev(i, "phase", phase="running", detail=f"step{i}") for i in range(1, 6)])
    send(client, tid, ev(6, "task_result", status="build_failed", reason="x"))
    client.post(f"/internal/tasks/{tid}/finished", json={"exit_code": 0}, headers=SUP)
    with s.c.stream("GET", f"/api/tasks/{tid}/stream", headers={"Last-Event-ID": "3"}) as r:
        body = "".join(r.iter_text())
    ids = [int(line[4:]) for line in body.splitlines() if line.startswith("id: ")]
    assert ids == [4, 5, 6] and "event: end" in body
    assert db.one("SELECT state FROM tasks WHERE id=?", (tid,))["state"] == "failed"


def test_secrets_redacted_from_events(client, app, login, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sk-super-secret-token-123456")
    s = login()
    p = create_project(s)
    tid = p["task_id"]
    claim(client)
    send(client, tid, ev(1, "assistant_message", text="key is sk-super-secret-token-123456 ok"))
    txt = (json.dumps(s.get(f"/api/tasks/{tid}/events").json(), ensure_ascii=False)
           + json.dumps(s.get(f"/api/projects/{p['project_id']}/messages").json(), ensure_ascii=False))
    assert "sk-super-secret-token-123456" not in txt and "已隐藏" in txt


def test_export_skips_git_build_and_symlinks(client, app, login):
    s = login()
    pid = create_project(s)["project_id"]
    ws = app.state.layout.project_dir(pid, "workspace")
    (ws / "src").mkdir()
    (ws / "src" / "A.java").write_text("class A {}")
    (ws / "build").mkdir()
    (ws / "build" / "big.bin").write_bytes(b"x")
    (ws / ".git").mkdir()
    (ws / ".git" / "HEAD").write_text("ref")
    (ws / "latest.log").write_text("private log")
    import io
    import zipfile
    names = zipfile.ZipFile(io.BytesIO(s.get(f"/api/projects/{pid}/export").content)).namelist()
    assert "orepro/src/A.java" in names and not any("/build/" in n or "/.git/" in n or n.endswith(".log") for n in names)
    names = zipfile.ZipFile(io.BytesIO(s.get(f"/api/projects/{pid}/export?history=1").content)).namelist()
    assert "orepro/.git/HEAD" in names


def test_decision_card_message_and_needs_decision_state(client, app, login):
    s = login()
    p = create_project(s)
    pid, tid = p["project_id"], p["task_id"]
    claim(client)
    send(client, tid,
         ev(1, "assistant_message", text="基础方块已完成。", purpose="develop"),
         ev(2, "decision_required", question="机器用电还是用燃料？<script>", source="weird", recommended=9,
            options=[{"label": "电力", "description": "FE 能量"}, {"label": "燃料", "description": "烧煤", "extra": "x"}, 42]),
         ev(3, "decision_required", question="只有一个选项", options=["A"]),  # invalid: never shown
         ev(4, "task_result", status="needs_decision", reason="等待你决定：机器用电还是用燃料？"))
    assert client.post(f"/internal/tasks/{tid}/finished", json={"exit_code": 0, "reason": "exited"}, headers=SUP).json()["state"] == "needs_decision"
    cards = [m for m in s.get(f"/api/projects/{pid}/messages").json() if m["meta"].get("decision")]
    assert len(cards) == 1
    assert cards[0]["role"] == "assistant" and cards[0]["meta"]["decision"] == {
        "question": "机器用电还是用燃料？<script>", "source": "reply",
        "options": [{"label": "电力", "description": "FE 能量"}, {"label": "燃料", "description": "烧煤"}]}
    final = [m["content"] for m in s.get(f"/api/projects/{pid}/messages").json() if m["role"] == "platform"][-1]
    assert "需要你做一个决定" in final
    t = s.get(f"/api/tasks/{tid}").json()
    assert t["terminal"] and t["state_label"] == "需要你决定"
    # the project is free again: the user's answer starts the next task in the same session
    r = s.post(f"/api/projects/{pid}/tasks", json={"prompt": "关于你上一轮提出的问题「机器用电还是用燃料？」，我的决定：电力", "client_request_id": "rid-answer-1"})
    assert r.status_code == 200


def test_project_quota_uses_cached_size_off_the_request_path(client, app, login, monkeypatch):
    from modstudio import paths
    s = login()
    p = create_project(s)
    pid, tid = p["project_id"], p["task_id"]
    claim(client)
    send(client, tid, ev(1, "task_result", status="needs_decision", reason="x"))
    client.post(f"/internal/tasks/{tid}/finished", json={"exit_code": 0}, headers=SUP)
    proj_dir = app.state.layout.project(pid)
    (proj_dir / "workspace").mkdir(parents=True, exist_ok=True)
    (proj_dir / "workspace" / "big.bin").write_bytes(b"x" * (3 * 1024 * 1024))
    paths.DIR_SIZES.refresh(proj_dir, wait=True)
    monkeypatch.setattr(app.state.settings, "project_disk_quota_mb", 2)
    calls = []
    monkeypatch.setattr(paths, "dir_size", lambda *a, **k: calls.append(a) or 0)
    r = s.post(f"/api/projects/{pid}/tasks", json={"prompt": "继续", "client_request_id": "rid-quota-1"})
    assert r.status_code == 507 and not calls  # decided from the cached measurement, no tree walk in the request


def test_billing_records_runs_and_totals(client, app, login):
    s = login()
    p = create_project(s)
    pid, tid = p["project_id"], p["task_id"]
    claim(client)
    sid = "11111111-2222-3333-4444-555555555555"
    use = {"input_tokens": 1_000_000, "output_tokens": 100_000, "cache_creation_input_tokens": 200_000, "cache_read_input_tokens": 300_000,
           "models": {"m": {"input_tokens": 1_000_000}}, "source": "result"}
    batch = [ev(1, "agent_end", purpose="develop", outcome="ok", session_id=sid, usage=use),
             ev(2, "agent_end", purpose="game_test", outcome="ok", session_id=sid,
                usage={"input_tokens": 500_000, "output_tokens": 0, "source": "transcript"}),
             ev(3, "agent_end", purpose="repair_build", outcome="timeout", session_id=sid, usage=None)]
    send(client, tid, *batch)
    send(client, tid, *batch)  # duplicate delivery never bills twice
    rows = db.query("SELECT purpose, source, cost_usd, price_input, price_output FROM usage_records WHERE task_id=? ORDER BY id", (tid,))
    # 1M * 4.8 + 0.1M * 24 + 0.2M cache write * 6 + 0.3M cache read * 0.24 = 4.8 + 2.4 + 1.2 + 0.072 = 8.472 ; 0.5M * 4.8 = 2.4
    assert [(r["purpose"], r["source"], r["cost_usd"]) for r in rows] == [("develop", "result", 8.472), ("game_test", "transcript", 2.4)]
    assert all(r["price_input"] == 4.8 and r["price_output"] == 24.0 for r in rows)
    send(client, tid, ev(4, "task_result", status="built_untested", reason="x"))
    client.post(f"/internal/tasks/{tid}/finished", json={"exit_code": 0}, headers=SUP)
    final = [m["content"] for m in s.get(f"/api/projects/{pid}/messages").json() if m["role"] == "platform"][-1]
    assert "本轮费用：$10.8720" in final and "输入 2,000,000 token" in final and "输出 100,000 token" in final
    pu = s.get(f"/api/projects/{pid}/usage").json()
    assert pu["total"]["cost_usd"] == 10.872 and pu["total"]["runs"] == 2 and pu["tasks"][0]["task_id"] == tid
    assert pu["prices"] == {"input": 4.8, "output": 24.0, "cache_write": 6.0, "cache_read": 0.24}
    assert s.get("/api/projects").json()[0]["cost_usd"] == 10.872
    assert s.get(f"/api/projects/{pid}").json()["cost_usd"] == 10.872
    mine = s.get("/api/usage").json()
    assert mine["total"]["cost_usd"] == 10.872 and mine["projects"][0]["project_id"] == pid
    assert s.get("/api/admin/usage").status_code == 403  # admin-only view of everyone's spending
    other = login("bob")
    assert other.get("/api/usage").json()["total"]["cost_usd"] == 0
    assert other.get(f"/api/projects/{pid}/usage").status_code == 404


def test_backfill_usage_from_session_transcripts(client, app, login, monkeypatch, capsys):
    from datetime import datetime, timezone
    from modstudio import cli
    s = login()
    p = create_project(s)
    pid, tid = p["project_id"], p["task_id"]
    claim(client)
    t0 = time.time() - 3600
    with db.tx() as c:
        c.execute("UPDATE tasks SET started_at=?, finished_at=?, state='built_untested' WHERE id=?", (t0, t0 + 600, tid))
    iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")
    tdir = app.state.layout.project(pid) / "claude" / "projects" / "workspace"
    tdir.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "assistant", "timestamp": iso(t0 + 10), "message": {"id": "m1", "model": "x", "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000}}},
             {"type": "assistant", "timestamp": iso(t0 + 10), "message": {"id": "m1", "model": "x", "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000}}},
             {"type": "assistant", "timestamp": iso(t0 + 9000), "message": {"id": "m2", "usage": {"input_tokens": 5, "output_tokens": 5}}}]
    (tdir / "s.jsonl").write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
    settings = app.state.settings
    args = type("A", (), {"dry_run": True})()
    assert cli.cmd_backfill_usage(args, settings) == 0
    assert db.one("SELECT COUNT(*) n FROM usage_records")["n"] == 0  # dry run writes nothing
    args.dry_run = False
    cli.cmd_backfill_usage(args, settings)
    cli.cmd_backfill_usage(args, settings)  # idempotent: tasks with records are skipped
    rows = db.query("SELECT task_id, source, cost_usd FROM usage_records")
    assert [(r["task_id"], r["source"], r["cost_usd"]) for r in rows] == [(tid, "backfill", 7.2)]  # m1 once; m2 is outside every task
    assert "合计 $7.2000" in capsys.readouterr().out


def test_reprice_usage_corrects_past_records(client, app, login, monkeypatch, capsys):
    from modstudio import cli
    s = login()
    p = create_project(s)
    tid = p["task_id"]
    claim(client)
    send(client, tid, ev(1, "agent_end", purpose="develop", outcome="ok",
                         usage={"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 1_000_000, "source": "result"}))
    assert db.one("SELECT cost_usd FROM usage_records")["cost_usd"] == 0.24
    monkeypatch.setattr(app.state.settings, "price_cache_read_per_mtok", 0.1)
    args = type("A", (), {"dry_run": True})()
    cli.cmd_reprice_usage(args, app.state.settings)
    assert db.one("SELECT cost_usd FROM usage_records")["cost_usd"] == 0.24
    args.dry_run = False
    cli.cmd_reprice_usage(args, app.state.settings)
    r = db.one("SELECT cost_usd, price_cache_read FROM usage_records")
    assert (r["cost_usd"], r["price_cache_read"]) == (0.1, 0.1)
    assert "$0.2400 → $0.1000" in capsys.readouterr().out


def test_index_references_assets_by_content_hash(client):
    r = client.get("/")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
    import re
    assert re.search(r'/static/app\.js\?v=[0-9a-f]{12}"', r.text) and re.search(r'/static/style\.css\?v=[0-9a-f]{12}"', r.text)
    assert client.get(re.search(r'/static/app\.js\?v=[0-9a-f]+', r.text).group(0)).status_code == 200


def test_volume_mode_moves_db_and_backs_up_after_a_big_task(tmp_path, monkeypatch, settings):
    import dataclasses
    from fastapi.testclient import TestClient
    import app as appmod
    from modstudio import auth, dbplace
    folder = settings.data_dir / "db"
    with TestClient(appmod.create_app(settings)) as c:  # first start: default, database in the data folder
        auth.create_user("root", "pw-root-12345", is_admin=True)
    assert (folder / dbplace.DB).exists()
    vol = settings.db_volume_dir
    vol.mkdir()
    s2 = dataclasses.replace(settings, db_dir=vol)  # start.ps1 -Db volume
    monkeypatch.setattr(dbplace, "start_backup_thread", lambda *a: dbplace.backup_if_due(*a))  # synchronous
    with TestClient(appmod.create_app(s2)) as c:
        assert (vol / dbplace.DB).exists() and not (folder / dbplace.DB).exists()
        r = c.post("/api/auth/login", json={"username": "root", "password": "pw-root-12345"})  # user came along
        assert r.status_code == 200, r.text
        csrf = r.json()["csrf"]
        health = c.get("/api/admin/health").json()["web"]["database"]
        assert health["location"] == "volume" and health["last_backup"]["reason"] == "移到 Docker 卷"
        r = c.post("/api/projects", headers={"X-CSRF-Token": csrf}, json={"name": "P", "mod_id": "pmod", "profile_id": "forge-1.20.1",
                                                                       "requirements": "x", "client_request_id": "rid-volume-1"})
        assert r.status_code == 200, r.text
        tid = r.json()["task_id"]
        claim(c)
        c.post(f"/internal/tasks/{tid}/finished", json={"exit_code": 1, "reason": "container_lost"}, headers=SUP)
        st = c.get("/api/admin/health").json()["web"]["database"]
        assert "大调" in st["last_backup"]["reason"] and st["pending"] == {"small": 0, "big": 0}  # a create task is big
    assert len(list((folder / dbplace.BACKUPS).glob("modstudio-*.sqlite"))) == 2


def test_effort_defaults_to_max_is_validated_and_reaches_the_task(client, app, login):
    s = login()
    assert s.get("/api/efforts").json()["default"] == "max"
    p = create_project(s, mod_id="effort1", rid="req-effort-1")
    pid = p["project_id"]
    assert s.get(f"/api/projects/{pid}").json()["project"]["effort"] == "max"
    assert s.post(f"/api/projects/{pid}/settings", json={"effort": "ultra"}).status_code == 400
    assert s.post(f"/api/projects/{pid}/settings", json={"effort": "low"}).json() == {"effort": "low"}
    assert s.get(f"/api/projects/{pid}").json()["project"]["effort"] == "low"
    task = claim(client)  # dispatched after the change: the task carries the new level
    spec = json.loads((app.state.layout.task_in(task["task_id"] if "task_id" in task else task["id"]) / "task.json").read_text(encoding="utf-8"))
    assert spec["effort"] == "low"
    r = s.post("/api/projects", json={"name": "E2", "mod_id": "effort2", "profile_id": "forge-1.20.1", "requirements": "x",
                                      "client_request_id": "req-effort-2", "effort": "turbo"})
    assert r.status_code == 400
    r = s.post("/api/projects", json={"name": "E3", "mod_id": "effort3", "profile_id": "forge-1.20.1", "requirements": "x",
                                      "client_request_id": "req-effort-3", "effort": "medium"})
    assert s.get(f"/api/projects/{r.json()['project_id']}").json()["project"]["effort"] == "medium"
    intruder = login("mallory")
    assert intruder.post(f"/api/projects/{pid}/settings", json={"effort": "max"}).status_code == 404
