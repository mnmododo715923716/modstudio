"""Runner orchestration with fake Claude/build/test steps (no Docker): repair budget is a program counter."""
import json
from pathlib import Path

import pytest

from runner import task as task_mod
from runner.claude_stream import StreamParser, ToolCall

ROOT = Path(__file__).resolve().parent.parent


class FakeRun:
    def __init__(self, outcome="ok"):
        self.outcome, self.detail, self.parser = outcome, "", StreamParser()


@pytest.fixture()
def runner(tmp_path, monkeypatch):
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "mcp-tools.json").write_text(json.dumps({"minecraft-dev": {"tools": [], "game_test": {"available": True, "present": ["run_game_test"], "reason": ""}}}))
    monkeypatch.setattr(task_mod, "SEED", seed)
    monkeypatch.setattr(task_mod, "PROFILES_DIR", ROOT / "profiles")
    monkeypatch.setattr(task_mod, "MCP_CONFIG", ROOT / "config" / "mcp.json")
    monkeypatch.setattr(task_mod, "TASK_OUT", tmp_path / "out")
    monkeypatch.setattr(task_mod, "TASK_IN", tmp_path / "in")

    def make(builds, tests=(), max_repairs=3, first="ok", decide=None):
        r = task_mod.Runner({"task_id": "t" * 32, "project_id": "p" * 32, "kind": "develop", "prompt": "x", "profile_id": "forge-1.20.1",
                             "mod": {"mod_id": "orepro"}, "limits": {"max_repair_rounds": max_repairs, "task_timeout_s": 7200}})
        calls = {"claude": [], "builds": 0, "tests": 0, "finish": None}
        builds, tests = list(builds), list(tests)
        r.prepare_workspace = lambda: setattr(r, "project", {"mod_id": "orepro"})
        r.game_data_dir = lambda: tmp_path / "mc"  # never touch the real HOME / cache paths
        r.start_desktop = lambda: setattr(r, "desktop_state", {"ready": True, "display": ":99"})
        r.restore_session = lambda: None
        r.kill_strays = lambda: 0  # never signal real processes from tests
        monkeypatch.setattr(task_mod.devguide, "write", lambda *a, **k: None)
        monkeypatch.setattr(task_mod.devguide, "render", lambda *a, **k: "")

        def claude(prompt, purpose):
            calls["claude"].append(purpose)
            r.decision = (decide or {}).get(purpose)
            return FakeRun(first if purpose == "develop" else "ok")

        def build():
            calls["builds"] += 1
            ok = builds.pop(0)
            ev = {"ok": ok, "failure": "" if ok else "gradle", "error_summary": "" if ok else "error: ';' expected", "attempt": calls["builds"],
                  "command": ["./gradlew"], "log_path": "/x", "commit": "c" * 40, "inspection": {"sha256": "s"}}
            r.builds.append(ev)
            return ev

        def game_test(b):
            calls["tests"] += 1
            st = tests.pop(0) if tests else "blocked"
            return {"status": st, "reason": st, "calls": [{"tool": "run_game_test", "is_error": st != "passed", "text": st}] if st != "blocked" else []}

        def finish(status, reason, test=None):
            calls["finish"] = (status, reason)
            return 0
        r.out.emit = lambda typ, **d: calls.setdefault("events", []).append((typ, d))

        r.claude_with_session_recovery = claude
        r.build_and_validate = build
        r.run_game_test = game_test
        r.finish = finish
        r.run()
        return r, calls
    return make


def test_build_failures_stop_after_budget(runner):
    r, calls = runner([False, False, False, False, False])
    assert calls["finish"][0] == "build_failed" and r.repairs_used == 3 and calls["builds"] == 4
    assert calls["claude"] == ["develop", "repair_build", "repair_build", "repair_build"]


def test_repair_then_success_then_untested(runner):
    r, calls = runner([False, True])
    assert calls["finish"][0] == "built_untested" and r.repairs_used == 1 and calls["tests"] == 1


def test_build_and_game_test_failures_share_one_budget(runner):
    r, calls = runner([False, True, True, True], tests=["failed", "failed", "passed"], max_repairs=3)
    # 1 build repair + 2 test repairs = 3; the third test passes
    assert calls["finish"][0] == "succeeded" and r.repairs_used == 3
    assert calls["claude"] == ["develop", "repair_build", "repair_test", "repair_test"]


def test_test_failure_after_budget_is_test_failed(runner):
    r, calls = runner([True, True], tests=["failed", "failed"], max_repairs=1)
    assert calls["finish"][0] == "test_failed" and r.repairs_used == 1


def test_zero_budget_and_agent_failure(runner):
    r, calls = runner([False], max_repairs=0)
    assert calls["finish"][0] == "build_failed" and calls["builds"] == 1
    r, calls = runner([], first="auth_error")
    assert calls["finish"][0] == "agent_failed" and calls["builds"] == 0
    r, calls = runner([], first="timeout")
    assert calls["finish"][0] == "timed_out"


def test_test_environment_error_does_not_burn_repairs(runner):
    r, calls = runner([True], tests=["error"], max_repairs=3)
    assert calls["finish"][0] == "built_untested" and r.repairs_used == 0 and calls["builds"] == 1


DECISION = {"question": "机器用电还是用燃料？", "options": [{"label": "电力", "description": "FE"}, {"label": "燃料", "description": "煤"}], "source": "reply"}


def test_decision_skips_build_and_waits_for_the_user(runner):
    r, calls = runner([True], decide={"develop": DECISION})
    assert calls["finish"][0] == "needs_decision" and "机器用电还是用燃料" in calls["finish"][1]
    assert calls["builds"] == 0 and calls["tests"] == 0
    assert ("decision_required", DECISION) in calls["events"]


def test_decision_during_repair_stops_the_loop(runner):
    r, calls = runner([False, True], decide={"repair_build": DECISION})
    assert calls["finish"][0] == "needs_decision" and calls["builds"] == 1 and r.repairs_used == 1


def test_claude_run_extracts_decision_from_reply_and_denials(tmp_path, monkeypatch):
    monkeypatch.setattr(task_mod, "SEED", tmp_path)
    (tmp_path / "mcp-tools.json").write_text("{}")
    monkeypatch.setattr(task_mod, "PROFILES_DIR", ROOT / "profiles")
    monkeypatch.setattr(task_mod, "MCP_CONFIG", ROOT / "config" / "mcp.json")
    monkeypatch.setattr(task_mod, "TASK_OUT", tmp_path / "out")
    monkeypatch.setattr(task_mod, "TASK_IN", tmp_path / "in")
    r = task_mod.Runner({"task_id": "t" * 32, "project_id": "p" * 32, "kind": "develop", "prompt": "x", "profile_id": "forge-1.20.1",
                         "mod": {"mod_id": "orepro"}, "limits": {"task_timeout_s": 7200}})
    r.kill_strays = lambda: 0
    events = []
    r.out.emit = lambda typ, **d: events.append((typ, d))
    replies = []

    def fake_run_claude(prompt, **kw):
        run = FakeRun()
        run.exit_code, run.duration_s, run.stderr_tail = 0, 1.0, ""
        text, calls = replies.pop(0)
        run.parser.texts = [text]
        run.parser.result = {"result": text, "permission_denials": []}
        for i, (name, inp) in enumerate(calls):
            run.parser.calls[f"toolu_{i}"] = ToolCall(f"toolu_{i}", name, inp, "Error: No such tool available", True)
        return run
    monkeypatch.setattr(task_mod, "run_claude", fake_run_claude)
    block = "已完成基础方块。\n\n```modstudio-decision\n" + json.dumps({"question": "选哪种？", "options": ["A", "B"], "recommended": 1}, ensure_ascii=False) + "\n```"
    replies.append((block, []))
    r.claude("p", "develop")
    assert r.decision == {"question": "选哪种？", "options": [{"label": "A", "description": ""}, {"label": "B", "description": ""}], "source": "reply", "recommended": 1}
    assert [d["text"] for t, d in events if t == "assistant_message"] == ["已完成基础方块。"]
    # headless Claude Code rejects the call ("No such tool available"); the runner reads its input
    ask = ("AskUserQuestion", {"questions": [{"question": "要不要加 GUI？", "header": "GUI",
           "options": [{"label": "要", "description": "做 GUI"}, {"label": "不要", "description": "纯方块"}], "multiSelect": False}]})
    replies.append(("我先停下等你选择。", [("Bash", {"command": "ls"}), ask]))
    r.claude("p", "repair_build")
    assert r.decision["question"] == "要不要加 GUI？" and r.decision["source"] == "ask_user_question"
    replies.append(("普通回复", []))
    r.claude("p", "develop")
    assert r.decision is None
    replies.append((block, []))
    r.claude("p", "game_test")  # the test phase never asks the user
    assert r.decision is None


def test_install_bridge_replaces_stale_copy_in_mods(tmp_path, monkeypatch):
    """The MCP never overwrites an existing bridge jar in ~/.minecraft/mods (deployModToModsDir), so an old
    unpatched copy there was loaded forever; the runner must replace it with the pinned jar."""
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "mcp-tools.json").write_text(json.dumps({"minecraft-mod": {"tools": [], "game_test": {"available": True, "present": ["screenshot"], "reason": ""}}}))
    monkeypatch.setattr(task_mod, "SEED", seed)
    monkeypatch.setattr(task_mod, "PROFILES_DIR", ROOT / "profiles")
    monkeypatch.setattr(task_mod, "MCP_CONFIG", ROOT / "config" / "mcp.json")
    monkeypatch.setattr(task_mod, "TASK_OUT", tmp_path / "out")
    monkeypatch.setattr(task_mod, "TASK_IN", tmp_path / "in")
    pinned_dir = tmp_path / "game-mods" / "minecraft-mod"
    pinned_dir.mkdir(parents=True)
    (pinned_dir / "1.21.1-neoforge.jar").write_bytes(b"patched bridge")
    monkeypatch.setattr(task_mod, "GAME_MODS_DIR", tmp_path / "game-mods")
    r = task_mod.Runner({"task_id": "t" * 32, "project_id": "p" * 32, "kind": "develop", "prompt": "x", "profile_id": "neoforge-1.21.1",
                         "mod": {"mod_id": "orepro"}, "limits": {"task_timeout_s": 7200}})
    mc = tmp_path / "mc"
    (mc / "mods").mkdir(parents=True)
    (mc / "mods" / "minecraft-mcp-1.21.1-neoforge.jar").write_bytes(b"old unpatched bridge")
    (mc / "mods" / "minecraft-mcp-1.21.1-neoforge-v0.4.19.jar").write_bytes(b"older")
    (mc / "mods" / "orepro-0.1.0.jar").write_bytes(b"user mod")
    r.game_data_dir = lambda: mc
    assert r.install_bridge() is None
    assert (mc / "mods" / "minecraft-mcp-1.21.1-neoforge.jar").read_bytes() == b"patched bridge"
    assert not (mc / "mods" / "minecraft-mcp-1.21.1-neoforge-v0.4.19.jar").exists()
    assert (mc / "mcp_launcher" / "modjars" / "minecraft-mcp-1.21.1-neoforge.jar").read_bytes() == b"patched bridge"
    assert (mc / "mods" / "orepro-0.1.0.jar").exists()  # other mods are prepare_game_env's business
    (pinned_dir / "1.21.1-neoforge.jar").unlink()
    assert "没有为 1.21.1-neoforge 固定" in r.install_bridge()


def test_agent_end_carries_run_usage_with_transcript_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(task_mod, "SEED", tmp_path)
    (tmp_path / "mcp-tools.json").write_text("{}")
    monkeypatch.setattr(task_mod, "PROFILES_DIR", ROOT / "profiles")
    monkeypatch.setattr(task_mod, "MCP_CONFIG", ROOT / "config" / "mcp.json")
    monkeypatch.setattr(task_mod, "TASK_OUT", tmp_path / "out")
    monkeypatch.setattr(task_mod, "TASK_IN", tmp_path / "in")
    monkeypatch.setattr(task_mod, "CONFIG_DIR", tmp_path / "claude")
    r = task_mod.Runner({"task_id": "t" * 32, "project_id": "p" * 32, "kind": "develop", "prompt": "x", "profile_id": "forge-1.20.1",
                         "mod": {"mod_id": "orepro"}, "limits": {"task_timeout_s": 7200}})
    r.kill_strays = lambda: 0
    events = []
    r.out.emit = lambda typ, **d: events.append((typ, d))
    sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    runs = []

    def fake_run_claude(prompt, **kw):
        run = FakeRun(runs[0][0])
        run.exit_code, run.duration_s, run.stderr_tail = 0, 1.0, ""
        run.parser.session_id = sid
        run.parser.result, run.parser.message_ids = runs.pop(0)[1:]
        return run
    monkeypatch.setattr(task_mod, "run_claude", fake_run_claude)
    runs.append(("ok", {"result": "done", "usage": {"input_tokens": 9, "output_tokens": 9},
                        "modelUsage": {"m": {"inputTokens": 999, "outputTokens": 999}},
                        "model_usage_since_last_result": {"m": {"inputTokens": 200, "outputTokens": 40}}}, {"x"}))
    r.claude("p", "develop")
    usage = [d["usage"] for t, d in events if t == "agent_end"][-1]
    assert (usage["input_tokens"], usage["output_tokens"], usage["source"]) == (200, 40, "result")
    tdir = tmp_path / "claude" / "projects" / task_mod.PROJECT_DIR_NAME
    tdir.mkdir(parents=True)
    (tdir / f"{sid}.jsonl").write_text("\n".join(json.dumps({"type": "assistant", "message": {"id": i, "usage": {"input_tokens": 100, "output_tokens": 20}}})
                                                 for i in ("before", "m1", "m2")))
    runs.append(("timeout", None, {"m1", "m2"}))  # timed out: no result event
    r.claude("p", "repair_build")
    usage = [d["usage"] for t, d in events if t == "agent_end"][-1]
    assert (usage["input_tokens"], usage["output_tokens"], usage["source"]) == (200, 40, "transcript")
