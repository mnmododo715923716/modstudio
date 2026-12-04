"""One-sentence mod idea -> requirements draft (2026-11-08). The model call is replaced; everything else is real:
the endpoint, the usage record without a project, the hourly limit, the billing totals and migration 0005."""
import json
import shutil
import sqlite3
import time

import pytest

from modstudio import db, drafts

GOOD = {"name": "矿石加工机", "mod_id": "orepro2", "description": "把矿石加工成两倍粉末",
        "requirements": "## 概述\n一台机器。\n## 验收标准\n- 放入铁矿石得到 2 个铁粉", "assumptions": ["使用 FE 能量"], "questions": ["要升级插槽吗？"]}
USAGE = {"input_tokens": 1000, "output_tokens": 2000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


@pytest.fixture()
def model(monkeypatch):
    calls = []

    def fake(system, idea, timeout=180.0):
        calls.append({"system": system, "idea": idea})
        return {"text": calls_text[0], "usage": dict(USAGE), "model": "claude-test"}
    calls_text = [json.dumps(GOOD, ensure_ascii=False)]
    monkeypatch.setattr(drafts, "call_model", fake)
    fake.calls, fake.text = calls, calls_text
    return fake


def test_draft_fills_fields_and_is_billed_without_a_project(client, login, model):
    s = login()
    r = s.post("/api/drafts/requirements", json={"idea": "做一台   矿石加工机", "profile_id": "forge-1.20.1"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["name"] == "矿石加工机" and d["mod_id"] == "orepro2" and d["requirements"].startswith("## 概述")
    assert d["assumptions"] == ["使用 FE 能量"] and d["questions"] == ["要升级插槽吗？"] and "warning" not in d
    assert d["cost_usd"] == pytest.approx(1000 * 4.8 / 1e6 + 2000 * 24 / 1e6)
    call = model.calls[0]
    assert call["idea"] == "做一台 矿石加工机"
    assert drafts.MARKER in call["system"] and "1.20.1" in call["system"] and "{" not in call["system"].split("只输出")[0]
    row = db.one("SELECT * FROM usage_records WHERE purpose=?", (drafts.PURPOSE,))
    assert row["project_id"] is None and row["task_id"] is None and row["output_tokens"] == 2000
    assert db.one("SELECT COUNT(*) n FROM projects")["n"] == 0  # nothing is created until the user submits

    usage = s.get("/api/usage").json()
    assert usage["drafts"]["runs"] == 1 and usage["total"]["cost_usd"] == pytest.approx(d["cost_usd"])
    assert usage["projects"] == []


def test_admin_usage_lists_drafts(client, login, model):
    login("bob").post("/api/drafts/requirements", json={"idea": "一把会发光的剑", "profile_id": "forge-1.20.1"})
    a = login("root", admin=True)
    usage = a.get("/api/admin/usage").json()
    assert usage["drafts"]["runs"] == 1 and usage["total"]["runs"] == 1


def test_bad_model_output_is_kept_as_requirements(client, login, model):
    model.text[0] = "抱歉，我先说明一下：这个模组应该……"
    d = login().post("/api/drafts/requirements", json={"idea": "做个模组", "profile_id": "forge-1.20.1"}).json()
    assert d["requirements"].startswith("抱歉") and d["warning"] and d["mod_id"] == "" and d["name"] == ""


def test_fenced_json_and_invalid_mod_id(client, login, model):
    model.text[0] = "```json\n" + json.dumps({**GOOD, "mod_id": "Bad Id!"}, ensure_ascii=False) + "\n```"
    d = login().post("/api/drafts/requirements", json={"idea": "做个模组", "profile_id": "forge-1.20.1"}).json()
    assert d["name"] == "矿石加工机" and d["mod_id"] == "" and "warning" not in d


def test_hourly_limit_and_input_checks(client, login, model):
    s = login()
    assert s.post("/api/drafts/requirements", json={"idea": "x", "profile_id": "forge-1.20.1"}).status_code == 422
    assert s.post("/api/drafts/requirements", json={"idea": "y" * 501, "profile_id": "forge-1.20.1"}).status_code == 422
    assert s.post("/api/drafts/requirements", json={"idea": "做个模组", "profile_id": "nope"}).status_code == 400
    uid = db.one("SELECT id FROM users WHERE username='alice'")["id"]
    with db.tx() as c:
        for i in range(drafts.MAX_PER_HOUR):
            c.execute("INSERT INTO usage_records(project_id, task_id, user_id, purpose, session_id, source, models, price_input, price_output, "
                      "price_cache_write, price_cache_read, cost_usd, dedupe_key, created_at) VALUES (NULL, NULL, ?, ?, '', 'result', '{}', 0, 0, 0, 0, 0, ?, ?)",
                      (uid, drafts.PURPOSE, f"seed-{i}", time.time()))
    r = s.post("/api/drafts/requirements", json={"idea": "做个模组", "profile_id": "forge-1.20.1"})
    assert r.status_code == 429 and not model.calls
    assert login("bob").post("/api/drafts/requirements", json={"idea": "做个模组", "profile_id": "forge-1.20.1"}).status_code == 200


def test_needs_login_and_csrf(client, login, model):
    s = login()
    assert client.post("/api/drafts/requirements", json={"idea": "做个模组", "profile_id": "forge-1.20.1"}).status_code in (401, 403)
    client.cookies.clear()
    assert client.post("/api/drafts/requirements", json={"idea": "做个模组", "profile_id": "forge-1.20.1"}).status_code == 401
    assert not model.calls


def test_unconfigured_provider_is_503(client, login):
    r = login().post("/api/drafts/requirements", json={"idea": "做个模组", "profile_id": "forge-1.20.1"})
    assert r.status_code == 503  # the test settings have no provider token


def test_migration_0005_keeps_existing_usage(tmp_path, monkeypatch):
    old = tmp_path / "old-migrations"
    old.mkdir()
    for f in sorted(db.MIGRATIONS.glob("*.sql")):
        if int(f.name.split("_", 1)[0]) < 5:
            shutil.copy(f, old / f.name)
    path = tmp_path / "m.sqlite3"
    db.configure(path)
    monkeypatch.setattr(db, "MIGRATIONS", old)
    db.migrate()
    c = sqlite3.connect(path)
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("INSERT INTO users(id, username, password_hash, is_admin, created_at) VALUES (1, 'u', 'x', 0, 0)")
    c.execute("INSERT INTO projects(id, owner_id, name, mod_id, package, mod_version, profile_id, minecraft, loader, loader_version, "
              "created_at, updated_at, deleted, create_request_id) VALUES ('p1', 1, 'P', 'pm', 'com.x', '0.1.0', 'forge-1.20.1', "
              "'1.20.1', 'forge', '47', 0, 0, 1, 'r1')")
    c.execute("INSERT INTO usage_records(project_id, task_id, user_id, purpose, session_id, source, input_tokens, output_tokens, models, "
              "price_input, price_output, price_cache_write, price_cache_read, cost_usd, dedupe_key, created_at) "
              "VALUES ('p1', NULL, 1, 'create', 's', 'result', 5, 6, '{}', 4.8, 24, 6, 0.24, 0.5, 'k1', 123)")
    c.commit()
    c.close()
    monkeypatch.setattr(db, "MIGRATIONS", db.Path(drafts.__file__).parent / "migrations")
    assert db.migrate() == [5]
    rows = db.query("SELECT project_id, input_tokens, cost_usd, dedupe_key FROM usage_records")
    assert [tuple(r) for r in rows] == [("p1", 5, 0.5, "k1")]
    notnull = {r["name"]: r["notnull"] for r in db.query("PRAGMA table_info(usage_records)")}
    assert notnull["project_id"] == 0 and notnull["user_id"] == 1
    idx = {r["name"] for r in db.query("PRAGMA index_list(usage_records)")}
    assert {"usage_project_idx", "usage_task_idx", "usage_user_idx", "usage_purpose_idx"} <= idx
    db.close_all()
