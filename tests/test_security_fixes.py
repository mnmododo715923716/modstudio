"""Regression tests for the security audit of 2026-11-07 (VERIFICATION §18). Attacks go through what an
attacker can really reach: the login endpoint, a second session, the upload endpoint, and the task output
directory that the (untrusted) task container can write."""
import asyncio
import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from conftest import SUP
from modstudio import auth, db
from test_control_api import claim, create_project, ev, put_candidate, send

posix = pytest.mark.skipif(os.name != "posix", reason="symlinks need POSIX (Linux container)")


@pytest.fixture()
def ip(monkeypatch):
    """Requests choose their client address with an X-Test-IP header."""
    monkeypatch.setattr(auth, "_client_ip", lambda request: request.headers.get("x-test-ip", "198.51.100.1"))
    return lambda addr: {"x-test-ip": addr}


def _login(client, user, pw, addr):
    return client.post("/api/auth/login", json={"username": user, "password": pw}, headers=addr)


# ----------------------------------------------------------------------------- finding 1
def test_failures_from_one_address_do_not_lock_the_owner_out(client, login, ip):
    login("bob")
    client.cookies.clear()
    for _ in range(8):
        assert _login(client, "bob", "wrong-password", ip("203.0.113.9")).status_code == 401
    assert _login(client, "bob", "pw-bob-12345", ip("203.0.113.9")).status_code == 429  # the guesser is stopped
    assert _login(client, "bob", "pw-bob-12345", ip("198.51.100.7")).status_code == 200  # the owner is not


def test_spraying_from_one_address_is_capped_and_rows_stay_bounded(client, ip):
    for i in range(30):
        assert _login(client, f"ghost{i}", "x", ip("203.0.113.50")).status_code == 401
    assert _login(client, "ghost-new", "x", ip("203.0.113.50")).status_code == 429
    n = db.one("SELECT COUNT(*) n FROM login_attempts WHERE ip=?", ("203.0.113.50",))["n"]
    assert n == 30  # refused attempts are not stored


def test_old_failures_are_removed_even_without_new_failures(client, login, ip):
    login("carol")
    client.cookies.clear()
    with db.tx() as c:
        c.execute("INSERT INTO login_attempts(username, ip, ts) VALUES ('x', '203.0.113.1', ?)", (time.time() - 7200,))
    assert _login(client, "carol", "pw-carol-12345", ip("198.51.100.8")).status_code == 200
    assert db.one("SELECT COUNT(*) n FROM login_attempts WHERE ts < ?", (time.time() - 3600,))["n"] == 0


# ----------------------------------------------------------------------------- finding 2
def test_password_change_revokes_other_sessions(app, login):
    from fastapi.testclient import TestClient
    login("dave")
    with TestClient(app) as a, TestClient(app) as b:
        ra = a.post("/api/auth/login", json={"username": "dave", "password": "pw-dave-12345"})
        assert b.post("/api/auth/login", json={"username": "dave", "password": "pw-dave-12345"}).status_code == 200
        r = a.post("/api/auth/password", json={"old_password": "pw-dave-12345", "new_password": "a-new-password-2026"},
                   headers={"X-CSRF-Token": ra.json()["csrf"]})
        assert r.status_code == 200 and r.json()["other_sessions_revoked"] >= 1
        assert b.get("/api/auth/me").status_code == 401   # the other (possibly stolen) session is gone
        assert a.get("/api/auth/me").status_code == 200   # the session that changed it stays


# ----------------------------------------------------------------------------- finding 3
def test_oversized_upload_is_refused_before_parsing(client, login, monkeypatch):
    from modstudio import files
    s = login()
    p = create_project(s, mod_id="upbig", rid="req-upload-big-1")
    parsed = []
    monkeypatch.setattr(files, "decode_text", lambda raw: parsed.append(len(raw)) or ("x", "utf-8"))
    limit = client.app.state.settings.upload_max_bytes
    r = s.post(f"/api/projects/{p['project_id']}/uploads", files={"file": ("latest.log", b"a" * (limit + 200_000))})
    assert r.status_code == 413 and not parsed


def test_body_limit_counts_streamed_bodies_and_caps_concurrent_uploads():
    from modstudio.bodylimit import MAX_CONCURRENT_UPLOADS, BodyLimit
    seen = {"read": 0}

    async def app(scope, receive, send):
        while True:
            m = await receive()
            seen["read"] += len(m.get("body", b""))
            if not m.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = BodyLimit(app, upload_max_bytes=1000)
    path = "/api/projects/" + "a" * 32 + "/uploads"

    def run(chunks, headers=()):
        sent = []
        it = iter([{"type": "http.request", "body": c, "more_body": i < len(chunks) - 1} for i, c in enumerate(chunks)])

        async def receive():
            return next(it)

        async def send(m):
            sent.append(m)
        asyncio.run(mw({"type": "http", "method": "POST", "path": path, "headers": list(headers)}, receive, send))
        return next(m["status"] for m in sent if m["type"] == "http.response.start")

    assert run([b"x" * 500] * 400) == 413                 # chunked, no Content-Length: cut off while streaming
    assert seen["read"] < 70_000 + 1000                    # stopped near the limit, not after 200 KB
    assert run([b"x"], [(b"content-length", b"999999")]) == 413
    assert run([b"x" * 10]) == 200
    mw.uploads_active = MAX_CONCURRENT_UPLOADS
    assert run([b"x"]) == 429


# ----------------------------------------------------------------------------- findings 4 and 5
def _task(client, login, mod):
    owner = login()
    project = create_project(owner, mod_id="orepro", rid="req-" + mod + "-0001")  # put_candidate builds an orepro jar
    return owner, project, claim(client)["task_id"]


def test_candidate_swapped_after_validation_cannot_change_the_archive(client, app, login, monkeypatch):
    from modstudio import ingest
    owner, project, tid = _task(client, login, "racejar")
    candidate = put_candidate(app, tid)
    original = Path(candidate["jar"]).read_bytes()
    real = ingest.jarcheck.inspect_jar

    def validate_then_attack(path, profile, mod_id):
        result = real(path, profile, mod_id)
        Path(candidate["jar"]).write_bytes(b"POISONED-AFTER-VALIDATION\n")  # the container rewrites ITS file
        return result
    monkeypatch.setattr(ingest.jarcheck, "inspect_jar", validate_then_attack)
    send(client, tid, ev(1, "build_candidate", **candidate))
    build = owner.get(f"/api/projects/{project['project_id']}/builds").json()["builds"][0]
    archived = app.state.layout.artifacts(project["project_id"]) / str(build["build_no"]) / candidate["jar_name"]
    assert build["status"] == "candidate" and archived.read_bytes() == original
    assert hashlib.sha256(archived.read_bytes()).hexdigest() == build["sha256"] == candidate["sha256"]
    assert not list((app.state.layout.artifacts(project["project_id"]) / ".staging").iterdir())


@posix
def test_candidate_symlink_is_rejected(client, app, login, tmp_path):
    owner, project, tid = _task(client, login, "linkjar")
    candidate = put_candidate(app, tid)
    jar = Path(candidate["jar"])
    target = tmp_path / "web-only.jar"
    target.write_bytes(jar.read_bytes())
    jar.unlink()
    jar.symlink_to(target)
    send(client, tid, ev(1, "build_candidate", **candidate))
    build = owner.get(f"/api/projects/{project['project_id']}/builds").json()["builds"][0]
    assert build["status"] == "rejected"


@posix
def test_evidence_swapped_for_a_symlink_after_listing_is_not_archived(client, app, login, monkeypatch, tmp_path):
    from modstudio import ingest
    owner, project, tid = _task(client, login, "linkev")
    candidate = put_candidate(app, tid)
    send(client, tid, ev(1, "build_candidate", **candidate))
    src = app.state.layout.task_out(tid) / "mcp" / "attempt-1"
    src.mkdir(parents=True, exist_ok=True)
    (src / "proof.txt").write_text("benign evidence")
    (src / "keep.txt").write_text("kept")
    outside = tmp_path / "other-project-secret.txt"
    outside.write_text("SENTINEL-OUTSIDE")
    real = ingest.copy_out

    def swap_then_copy(base, parts, dest, max_bytes):
        if parts[-1] == "proof.txt":  # between the directory listing and the open
            (src / "proof.txt").unlink()
            (src / "proof.txt").symlink_to(outside)
        return real(base, parts, dest, max_bytes)
    monkeypatch.setattr(ingest, "copy_out", swap_then_copy)
    send(client, tid, ev(2, "game_test_result", attempt=1, status="passed", evidence_dir=True, reason="t", calls=[]))
    archive = app.state.layout.artifacts(project["project_id"]) / "1" / "mcp"
    assert not (archive / "proof.txt").exists() and (archive / "keep.txt").read_text() == "kept"
    assert "SENTINEL-OUTSIDE" not in "".join(p.read_text() for p in archive.iterdir())


@posix
def test_evidence_directory_swapped_for_a_symlink_is_not_followed(client, app, login, monkeypatch, tmp_path):
    from modstudio import ingest
    owner, project, tid = _task(client, login, "linkdir")
    candidate = put_candidate(app, tid)
    send(client, tid, ev(1, "build_candidate", **candidate))
    mcp = app.state.layout.task_out(tid) / "mcp"
    (mcp / "attempt-1").mkdir(parents=True, exist_ok=True)
    (mcp / "attempt-1" / "proof.txt").write_text("benign")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "proof.txt").write_text("SENTINEL-DIR")
    real = ingest.copy_out

    def swap_dir(base, parts, dest, max_bytes):
        import shutil
        shutil.rmtree(mcp / "attempt-1")
        (mcp / "attempt-1").symlink_to(elsewhere, target_is_directory=True)
        return real(base, parts, dest, max_bytes)
    monkeypatch.setattr(ingest, "copy_out", swap_dir)
    send(client, tid, ev(2, "game_test_result", attempt=1, status="passed", evidence_dir=True, reason="t", calls=[]))
    archive = app.state.layout.artifacts(project["project_id"]) / "1" / "mcp"
    assert not archive.exists() or "SENTINEL-DIR" not in "".join(p.read_text() for p in archive.iterdir())


@posix
def test_result_json_symlink_is_not_read(client, app, login, tmp_path):
    owner, project, tid = _task(client, login, "linkres")
    secret = tmp_path / "project.json"
    secret.write_text(json.dumps({"status": "succeeded", "mod_id": "someone-else", "secret": "SENTINEL"}))
    (app.state.layout.task_out(tid) / "result.json").symlink_to(secret)
    r = client.post(f"/internal/tasks/{tid}/finished", json={"exit_code": 0, "reason": "exited"}, headers=SUP)
    assert r.json()["state"] == "interrupted"
    assert "SENTINEL" not in json.dumps(owner.get(f"/api/tasks/{tid}").json())


# ----------------------------------------------------------------------------- finding 7
def test_disabling_a_user_cancels_queued_work_and_claims_skip_it(client, login):
    owner = login("erin")
    p1 = create_project(owner, mod_id="erinone", rid="req-erin-0001")
    running = claim(client)  # p1's task is now dispatched
    p2 = create_project(owner, mod_id="erintwo", rid="req-erin-0002")  # stays queued
    admin = login("root", admin=True)
    uid = next(u["id"] for u in admin.get("/api/admin/users").json() if u["username"] == "erin")
    r = admin.post(f"/api/admin/users/{uid}", json={"disabled": True}).json()
    assert r["tasks_cancelled"] == 1 and r["tasks_stopping"] == 1
    t2 = db.one("SELECT state, exit_reason FROM tasks WHERE id=?", (p2["task_id"],))
    assert (t2["state"], t2["exit_reason"]) == ("cancelled", "owner_disabled")
    assert db.one("SELECT cancel_requested FROM tasks WHERE id=?", (running["task_id"],))["cancel_requested"] == 1
    with db.tx() as c:  # even a queued task that slipped through is never handed out
        c.execute("UPDATE tasks SET state='queued' WHERE id=?", (p2["task_id"],))
    assert client.post("/internal/supervisor/claim", json={"supervisor_id": "sup-test"}, headers=SUP).json()["task"] is None


# ----------------------------------------------------------------------------- finding 6
def test_task_containers_get_a_task_token_not_the_provider_key(tmp_path, monkeypatch):
    from msshared import proxytoken
    import test_stability as ts
    if True:  # same set-up as the test_stability fixture, plus an image API
        env = tmp_path / ".env"
        env.write_text(f"MODSTUDIO_SUPERVISOR_TOKEN={'t' * 40}\nMODSTUDIO_HOST_DATA_DIR={tmp_path / 'data'}\nMODSTUDIO_PROXY_KEY={'k' * 40}\n"
                       "ANTHROPIC_BASE_URL=https://relay.example\nANTHROPIC_AUTH_TOKEN=sk-real-provider-key\nANTHROPIC_MODEL=m\n"
                       "IMAGE_API_ENABLED=1\nIMAGE_API_BASE_URL=https://img.example\nIMAGE_API_KEY=sk-real-image-key\nIMAGE_MODEL_ID=x\n",
                       encoding="utf-8")
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / ".supervisor-id").write_text("sup")
        fd = ts.FakeDocker("sup")
        monkeypatch.setattr(ts.rs, "docker", fd)
        sup = ts.rs.Supervisor(ts.rs.Config(env))
        sup.api, sup.image_id, sup.proxy_ok, sup.fd = ts.FakeApi(), "img", True, fd
    sup.api.claims = [ts.claim_spec()]
    ts.run_ticks(sup, 1)
    env_text = sup.fd.env_files[-1]
    assert "sk-real-provider-key" not in env_text and "sk-real-image-key" not in env_text
    values = dict(line.split("=", 1) for line in env_text.splitlines() if "=" in line)
    assert values["ANTHROPIC_BASE_URL"] == "http://modstudio-llmproxy:8080/anthropic" and "ANTHROPIC_API_KEY" not in values
    assert proxytoken.verify("k" * 40, values["ANTHROPIC_AUTH_TOKEN"]) == ts.TID
    assert values["IMAGE_API_BASE_URL"] == "http://modstudio-llmproxy:8080/image"


def test_no_claims_without_a_healthy_proxy(tmp_path, monkeypatch):
    import test_stability as ts
    env = tmp_path / ".env"
    env.write_text(f"MODSTUDIO_SUPERVISOR_TOKEN={'t' * 40}\nMODSTUDIO_HOST_DATA_DIR={tmp_path / 'data'}\n", encoding="utf-8")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / ".supervisor-id").write_text("sup")
    monkeypatch.setattr(ts.rs, "docker", ts.FakeDocker("sup"))
    sup = ts.rs.Supervisor(ts.rs.Config(env))
    sup.api, sup.image_id = ts.FakeApi(), "img"
    sup.check_proxy()  # no MODSTUDIO_PROXY_KEY: never fall back to handing out the real key
    assert not sup.proxy_ok and "MODSTUDIO_PROXY_KEY" in sup.proxy_detail
    sup.api.claims = [ts.claim_spec()]
    ts.run_ticks(sup, 1)
    assert not sup.api.paths("/claim")


def test_proxy_token_verification():
    from msshared import proxytoken
    key = "k" * 40
    tok = proxytoken.mint(key, "a" * 32, time.time() + 60)
    assert proxytoken.verify(key, tok) == "a" * 32
    assert proxytoken.verify("x" * 40, tok) is None                      # other key
    assert proxytoken.verify(key, tok[:-1] + ("0" if tok[-1] != "0" else "1")) is None  # tampered
    assert proxytoken.verify(key, proxytoken.mint(key, "a" * 32, time.time() - 1)) is None  # expired
    assert proxytoken.verify(key, "sk-real-provider-key") is None


def test_proxy_forwards_only_model_paths_with_valid_tokens(monkeypatch):
    """The proxy replaces the task token by the real credential and refuses everything else."""
    import httpx
    from fastapi.testclient import TestClient
    from msshared import proxytoken
    from modstudio import llmproxy
    seen = []

    def upstream(request: httpx.Request):
        seen.append((str(request.url), request.headers.get("authorization"), request.headers.get("x-api-key")))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=httpx.ByteStream(b"event: message_stop\ndata: {}\n\n"))
    real_client = httpx.AsyncClient
    monkeypatch.setattr(llmproxy.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(upstream)))
    key = "k" * 40
    app = llmproxy.create_app({"MODSTUDIO_PROXY_KEY": key, "ANTHROPIC_BASE_URL": "https://relay.example", "ANTHROPIC_AUTH_TOKEN": "sk-real",
                               "ANTHROPIC_MODEL": "m"})
    tok = proxytoken.mint(key, "a" * 32, time.time() + 60)
    with TestClient(app) as c:
        assert c.get("/healthz").json()["ok"] is True
        r = c.post("/anthropic/v1/messages?beta=true", headers={"authorization": f"Bearer {tok}"}, json={"x": 1})
        assert r.status_code == 200 and b"message_stop" in r.content
        assert seen[-1] == ("https://relay.example/v1/messages?beta=true", "Bearer sk-real", None)
        assert c.post("/anthropic/v1/messages", headers={"authorization": "Bearer sk-real"}, json={}).status_code == 401
        assert c.post("/anthropic/v1/messages", json={}).status_code == 401
        assert c.get("/anthropic/admin/keys", headers={"authorization": f"Bearer {tok}"}).status_code == 404
        assert c.post("/image/v1/images/generations", headers={"authorization": f"Bearer {tok}"}, json={}).status_code == 404  # not enabled
        assert len(seen) == 1
