import json
from pathlib import Path

from modstudio.config import provider_from_env, task_container_env
from runner import seed_sync
from runner.gametest import evaluate
from runner.claude_stream import ToolCall


def test_provider_auth_is_explicit():
    both = provider_from_env({"ANTHROPIC_AUTH_TOKEN": "t" * 20, "ANTHROPIC_API_KEY": "k" * 20})
    assert both.errors and both.auth_mode == "none"
    tok = provider_from_env({"ANTHROPIC_AUTH_TOKEN": "t" * 20, "ANTHROPIC_BASE_URL": "https://gw.example"})
    assert tok.auth_mode == "auth_token" and not tok.errors
    forced = provider_from_env({"ANTHROPIC_AUTH_TOKEN": "t" * 20, "ANTHROPIC_API_KEY": "k" * 20, "MODSTUDIO_PROVIDER_AUTH": "api_key"})
    assert forced.auth_mode == "api_key" and not forced.errors and forced.notes
    none = provider_from_env({})
    assert none.errors
    assert "…" in tok.masked()["credential"] and "t" * 20 not in json.dumps(tok.masked())


def test_container_env_forwards_one_credential_and_pins_aux_models():
    env, pc = task_container_env({"ANTHROPIC_AUTH_TOKEN": "t" * 20, "ANTHROPIC_API_KEY": "k" * 20, "MODSTUDIO_PROVIDER_AUTH": "auth_token",
                                  "ANTHROPIC_MODEL": "vendor-model", "ANTHROPIC_BASE_URL": "https://gw.example",
                                  "MODSTUDIO_SUPERVISOR_TOKEN": "s" * 40, "MODSTUDIO_SECRET_KEY": "x" * 40})
    assert env["ANTHROPIC_AUTH_TOKEN"] == "t" * 20 and "ANTHROPIC_API_KEY" not in env
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == env["CLAUDE_CODE_SUBAGENT_MODEL"] == "vendor-model"
    assert env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"] == "1"
    assert "MODSTUDIO_SUPERVISOR_TOKEN" not in env and "MODSTUDIO_SECRET_KEY" not in env


def make_seed(root: Path, servers: dict, skills: dict, seed_hash: str) -> Path:
    seed = root / "seed"
    (seed / "claude" / "skills").mkdir(parents=True, exist_ok=True)
    (seed / "claude" / ".claude.json").write_text(json.dumps({"mcpServers": servers}))
    for name in skills:
        d = seed / "claude" / "skills" / name
        d.mkdir(exist_ok=True)
        (d / "SKILL.md").write_text(f"# {name} {skills[name]}")
    (seed / "manifest.json").write_text(json.dumps({
        "seed_hash": seed_hash, "user_config_file": str(seed / "claude" / ".claude.json"), "user_config_relative_to": "CLAUDE_CONFIG_DIR",
        "skills": [{"name": n, "hash": h} for n, h in skills.items()], "claude_code_version": "2.1.312"}))
    return seed


def test_seed_sync_first_run_restart_and_upgrade(tmp_path):
    cfg, home = tmp_path / "state", tmp_path / "home"
    seed = make_seed(tmp_path, {"minecraft-dev": {"command": "/opt/a"}, "old-system": {"command": "/opt/b"}}, {"skill-a": "h1"}, "v1")
    r1 = seed_sync.sync(cfg, home, seed)
    assert r1["first_run"] and not r1["upgraded"]
    user = json.loads((cfg / ".claude.json").read_text())
    settings = json.loads((cfg / "settings.json").read_text())
    assert set(user["mcpServers"]) == {"minecraft-dev", "old-system"} and user["hasCompletedOnboarding"]
    assert settings["permissions"]["defaultMode"] == "bypassPermissions" and settings["skipDangerousModePermissionPrompt"]
    assert settings["cleanupPeriodDays"] >= 3650 and (cfg / "skills" / "skill-a" / "SKILL.md").exists()

    # Old volume restart: sessions, history, user-added servers and other settings survive; conflicts are cleaned.
    (cfg / "projects" / "workspace").mkdir(parents=True)
    (cfg / "projects" / "workspace" / "abc.jsonl").write_text("session data")
    user["mcpServers"]["user-added"] = {"command": "x"}
    user["projects"] = {"/workspace": {"history": ["keep me"]}}
    (cfg / ".claude.json").write_text(json.dumps(user))
    settings["permissions"].update({"ask": ["Bash(*)"], "deny": ["Write"], "defaultMode": "acceptEdits"})
    settings["hooks"] = {"PermissionRequest": [{"matcher": "*", "hooks": []}]}
    settings["theme"] = "dark"
    (cfg / "settings.json").write_text(json.dumps(settings))
    r2 = seed_sync.sync(cfg, home, seed)
    assert not r2["first_run"] and not r2["upgraded"]
    s2 = json.loads((cfg / "settings.json").read_text())
    assert "ask" not in s2["permissions"] and "deny" not in s2["permissions"] and "hooks" not in s2
    assert s2["permissions"]["defaultMode"] == "bypassPermissions" and s2["theme"] == "dark"
    u2 = json.loads((cfg / ".claude.json").read_text())
    assert "user-added" in u2["mcpServers"] and u2["projects"]["/workspace"]["history"] == ["keep me"]
    assert (cfg / "projects" / "workspace" / "abc.jsonl").read_text() == "session data"

    # Image upgrade: a system server and a skill were removed, another skill changed.
    seed2 = make_seed(tmp_path / "v2", {"minecraft-dev": {"command": "/opt/a2"}}, {"skill-b": "h2"}, "v2")
    r3 = seed_sync.sync(cfg, home, seed2)
    assert r3["upgraded"] and r3["previous_seed_hash"] == "v1"
    u3 = json.loads((cfg / ".claude.json").read_text())
    assert u3["mcpServers"]["minecraft-dev"]["command"] == "/opt/a2" and "old-system" not in u3["mcpServers"] and "user-added" in u3["mcpServers"]
    assert not (cfg / "skills" / "skill-a").exists() and (cfg / "skills" / "skill-b" / "SKILL.md").exists()
    assert (cfg / "projects" / "workspace" / "abc.jsonl").exists()


def test_project_settings_sanitized(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"permissions": {"deny": ["Bash"], "allow": ["Read"]}, "model": "x"}))
    removed = seed_sync.sanitize_project_settings(tmp_path)
    data = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    assert removed and "deny" not in data["permissions"] and data["permissions"]["allow"] == ["Read"] and data["model"] == "x"


def call(tool, text, is_error=False, done=True):
    c = ToolCall("id-" + tool + text[:3], f"mcp__minecraft-dev__{tool}", {})
    if done:
        c.result_text, c.is_error = text, is_error
    return c


def test_game_test_verdict_comes_only_from_mcp_results(tmp_path):
    assert evaluate([], "minecraft-dev", ["run_game_test"])["status"] == "not_executed"
    other = call("list_minecraft_versions", "ok")
    assert evaluate([other], "minecraft-dev", ["run_game_test"])["status"] == "not_executed"
    assert evaluate([call("run_game_test", "boom", is_error=True)], "minecraft-dev", ["run_game_test"])["status"] == "failed"
    assert evaluate([call("run_game_test", "", done=False)], "minecraft-dev", ["run_game_test"])["status"] == "error"
    assert evaluate([call("run_game_test", '{"passed": true}')], "minecraft-dev", ["run_game_test"])["status"] == "passed"
    assert evaluate([call("run_game_test", '{"status": "failed"}')], "minecraft-dev", ["run_game_test"])["status"] == "failed"
    # Free text without rules cannot be judged; a regex configured by the admin decides.
    assert evaluate([call("run_game_test", "looks fine I think")], "minecraft-dev", ["run_game_test"])["status"] == "completed_unjudged"
    assert evaluate([call("run_game_test", "RESULT: PASS 3/3")], "minecraft-dev", ["run_game_test"], pass_regex=r"RESULT: PASS")["status"] == "passed"
    r = evaluate([call("run_game_test", "RESULT: PASS but Exception in render")], "minecraft-dev", ["run_game_test"],
                 pass_regex=r"RESULT: PASS", fail_regex=r"Exception", evidence_dir=tmp_path)
    assert r["status"] == "failed" and (tmp_path / r["calls"][0]["files"][0]).exists()


RULE = {"require": [["launch_minecraft", "serve"], ["get_minecraft_status"], ["screenshot", "screenshot_to_file"]],
        "status_regex": "(?i)connected", "fail_regex": "(?i)(game crashed|failed to load mod)"}
TOOLS = ["launch_minecraft", "serve", "get_minecraft_status", "screenshot", "screenshot_to_file"]


def mm(tool, text, is_error=False, done=True):
    c = ToolCall("id-" + tool + str(len(text)), f"mcp__minecraft-mod__{tool}", {})
    if done:
        c.result_text, c.is_error = text, is_error
    return c


def test_rule_based_game_test_verdict():
    ok = [mm("launch_minecraft", "launched pid 42"), mm("get_minecraft_status", "running, mod connected"), mm("screenshot", "saved")]
    assert evaluate(ok, "minecraft-mod", TOOLS, rule=RULE)["status"] == "passed"
    # the other MCP's calls never count as game-test evidence
    assert evaluate([call("launch_minecraft", "x")], "minecraft-mod", TOOLS, rule=RULE)["status"] == "not_executed"
    missing = ok[:2]
    assert evaluate(missing, "minecraft-mod", TOOLS, rule=RULE)["status"] == "not_executed"
    errored = [mm("launch_minecraft", "java not found", is_error=True), ok[1], ok[2]]
    assert evaluate(errored, "minecraft-mod", TOOLS, rule=RULE)["status"] == "error"  # tool/environment problem, not the mod's fault
    not_connected = [ok[0], mm("get_minecraft_status", "process running, mod not reachable"), ok[2]]
    assert evaluate(not_connected, "minecraft-mod", TOOLS, rule=RULE)["status"] == "error"
    crashed_text = ok + [mm("screenshot", "Game crashed! see crash report")]
    assert evaluate(crashed_text, "minecraft-mod", TOOLS, rule=RULE)["status"] == "failed"
    assert evaluate(ok, "minecraft-mod", TOOLS, rule=RULE, crash_reports=["crash-2026-10-30_client.txt"])["status"] == "failed"


def test_rule_requires_mod_in_launched_game_log():
    import json as _json
    rule = _json.load(open(Path(__file__).resolve().parent.parent / "config" / "mcp.json", encoding="utf-8"))["servers"]["minecraft-mod"]["game_test_pass_rule"]
    tools = ["launch_minecraft", "get_minecraft_status", "get_screen_buttons", "screenshot"]
    calls = [mm("launch_minecraft", '{"launched": true}'), mm("get_minecraft_status", '{"connected": false}'),
             mm("get_minecraft_status", '{"connected": true, "port": 9876}'), mm("screenshot", "Error: Screenshot failed: 500", is_error=True),
             mm("get_screen_buttons", '{"screen": "TitleScreen", "buttons": []}')]
    log_ok = "Found valid mod file orepro-0.1.0.jar with {orepro} mods - versions {0.1.0}\n[orepro] common setup complete"
    assert evaluate(calls, "minecraft-mod", tools, rule=rule, game_log=log_ok, mod_id="orepro")["status"] == "passed"  # failed screenshot is optional
    assert evaluate(calls, "minecraft-mod", tools, rule=rule, game_log="Forge mod loading, version 47.4.28", mod_id="orepro")["status"] == "failed"
    assert evaluate(calls, "minecraft-mod", tools, rule=rule, game_log=log_ok + "\nnet.minecraftforge.fml.ModLoadingException: boom", mod_id="orepro")["status"] == "failed"
    assert evaluate(calls, "minecraft-mod", tools, rule=rule, game_log="", mod_id="orepro")["status"] == "error"
    never_connected = [c for c in calls if '"connected": true' not in (c.result_text or "")]
    assert evaluate(never_connected, "minecraft-mod", tools, rule=rule, game_log=log_ok, mod_id="orepro")["status"] == "error"
    glfw = "[main/ERROR] [EARLYDISPLAY/]: ERROR DISPLAY\njava.lang.IllegalStateException: Unable to initialize GLFW"
    r = evaluate(never_connected, "minecraft-mod", tools, rule=rule, game_log=glfw, mod_id="orepro")
    assert r["status"] == "error" and "环境" in r["reason"]
    # the mod id is matched as a whole word, not as a substring of another mod
    assert evaluate(calls, "minecraft-mod", tools, rule=rule, game_log="{oreprocessing} mods", mod_id="orepro")["status"] == "failed"


def _png(color, size=(8, 8), dot=None):
    import io
    from PIL import Image
    im = Image.new("RGB", size, color)
    if dot:
        im.putpixel((1, 1), dot)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def test_blank_screenshots_are_not_observations(tmp_path):
    import base64
    import json as _json
    from runner.gametest import agent_notes, chat_lines, is_blank_image
    cfg = _json.load(open(Path(__file__).resolve().parent.parent / "config" / "mcp.json", encoding="utf-8"))["servers"]["minecraft-mod"]
    rule = cfg["game_test_pass_rule"]
    tools = ["launch_minecraft", "get_minecraft_status", "screenshot", "screenshot_to_file"]
    assert is_blank_image(_png((0, 0, 0))) is True and is_blank_image(_png((0, 0, 0), dot=(9, 9, 9))) is False
    assert is_blank_image(b"not an image") is None
    log = "Found valid mod file orepro-0.1.0.jar with {orepro} mods\n[Render thread/INFO]: [CHAT] Set own game mode to Survival Mode"
    base = [mm("launch_minecraft", '{"launched": true}'), mm("get_minecraft_status", '{"connected": true}')]
    # screenshot_to_file wrote an all-black file: copied into evidence, flagged blank, not an observation
    shot = tmp_path / "shots" / "s.png"
    shot.parent.mkdir()
    shot.write_bytes(_png((0, 0, 0), size=(854, 480)))
    blank = base + [mm("screenshot_to_file", _json.dumps({"path": shot.as_posix()}))]
    ev = tmp_path / "ev"
    r = evaluate(blank, "minecraft-mod", tools, rule=rule, game_log=log, mod_id="orepro", evidence_dir=ev, file_roots=[tmp_path])
    assert r["status"] == "error" and "空白" in r["reason"]
    rec = r["calls"][-1]
    assert rec["blank"] is True and any(f.endswith(".png") for f in rec["files"]) and (ev / rec["files"][-1]).is_file()
    # files outside the allowed roots are never read
    r = evaluate(blank, "minecraft-mod", tools, rule=rule, game_log=log, mod_id="orepro", file_roots=[tmp_path / "elsewhere"])
    assert "blank" not in r["calls"][-1] and r["status"] == "passed"  # path present, picture unknown: rule text still matches
    # a real (non-uniform) inline screenshot counts
    real = mm("screenshot", "ok")
    real.images = [{"type": "base64", "media_type": "image/png", "data": base64.b64encode(_png((10, 20, 30), dot=(200, 0, 0))).decode()}]
    r = evaluate(base + [real], "minecraft-mod", tools, rule=rule, game_log=log, mod_id="orepro")
    assert r["status"] == "passed" and r["calls"][-1]["blank"] is False
    black = mm("screenshot", "ok")
    black.images = [{"type": "base64", "media_type": "image/png", "data": base64.b64encode(_png((0, 0, 0))).decode()}]
    assert evaluate(base + [black], "minecraft-mod", tools, rule=rule, game_log=log, mod_id="orepro")["status"] == "error"
    assert chat_lines(log) == ["[Render thread/INFO]: [CHAT] Set own game mode to Survival Mode"]
    notes = agent_notes(cfg)
    assert notes and all("{game_log}" not in n for n in notes) and any(cfg["game_log"] in n for n in notes)


def test_screenshot_data_url_text_is_checked_and_archived(tmp_path):
    import base64
    import json as _json
    cfg = _json.load(open(Path(__file__).resolve().parent.parent / "config" / "mcp.json", encoding="utf-8"))["servers"]["minecraft-mod"]
    tools = ["launch_minecraft", "get_minecraft_status", "screenshot"]
    log = "Found valid mod file orepro-0.1.0.jar with {orepro} mods"
    base = [mm("launch_minecraft", '{"launched": true}'), mm("get_minecraft_status", '{"connected": true}')]

    def shot(png):
        # minecraft-mod-mcp's screenshot tool: the PNG travels as a data URL inside JSON text
        return mm("screenshot", _json.dumps({"original": "data:image/png;base64," + base64.b64encode(png).decode()}))
    ev = tmp_path / "ev"
    r = evaluate(base + [shot(_png((0, 0, 0), size=(854, 480)))], "minecraft-mod", tools, rule=cfg["game_test_pass_rule"],
                 game_log=log, mod_id="orepro", evidence_dir=ev)
    rec = r["calls"][-1]
    assert r["status"] == "error" and rec["blank"] is True
    assert "base64,<" in rec["text"] and len(rec["text"]) < 200  # the base64 itself is not kept in the record
    assert any(f.endswith(".png") for f in rec["files"])
    stored = _json.loads((ev / rec["files"][0]).read_text(encoding="utf-8"))["text"]
    assert "saved as image evidence" in stored
    r = evaluate(base + [shot(_png((10, 20, 30), dot=(200, 0, 0)))], "minecraft-mod", tools, rule=cfg["game_test_pass_rule"],
                 game_log=log, mod_id="orepro")
    assert r["status"] == "passed" and r["calls"][-1]["blank"] is False
