import json

from runner.claude_stream import StreamParser, classify

INIT = {"type": "system", "subtype": "init", "session_id": "11111111-2222-3333-4444-555555555555", "permissionMode": "bypassPermissions",
        "model": "m", "tools": ["Bash", "mcp__minecraft-dev__list_minecraft_versions"], "mcp_servers": [{"name": "minecraft-dev", "status": "connected"}]}


def lines(*evs):
    return "".join(json.dumps(e) + "\n" for e in evs)


def test_parses_init_text_tools_and_result_across_chunk_boundaries():
    p = StreamParser()
    stream = lines(
        INIT,
        {"type": "assistant", "message": {"id": "m1", "content": [{"type": "thinking", "thinking": "secret"}, {"type": "text", "text": "正在开发"},
                                                                {"type": "tool_use", "id": "t1", "name": "mcp__minecraft-dev__list_minecraft_versions", "input": {}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "1.20.1"}]}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "完成", "session_id": INIT["session_id"], "permission_denials": []},
    )
    out = []
    for i in range(0, len(stream), 7):  # arbitrary split points, including mid-UTF-8 text in str form
        out += p.feed(stream[i:i + 7])
    out += p.flush()
    types = [e["type"] for e in out]
    assert types == ["agent_init", "assistant_text", "tool_use", "tool_result", "agent_result"]
    assert p.session_id == INIT["session_id"]
    assert all("secret" not in json.dumps(e) for e in out), "thinking must never surface"
    call = p.mcp_calls("minecraft-dev")[0]
    assert call.result_text == "1.20.1" and call.is_error is False
    assert p.final_text == "完成"


def test_tolerates_noise_and_unknown_events():
    p = StreamParser()
    out = p.feed("npm WARN something\n" + lines({"type": "brand_new_event", "x": 1}, INIT))
    assert out[0]["type"] == "agent_noise"
    assert out[1] == {"type": "agent_event_unknown", "raw_type": "brand_new_event"}
    assert out[2]["type"] == "agent_init"
    assert p.noise_lines == 1


def test_partial_messages_only_when_enabled_and_not_duplicated_into_final():
    delta = {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hel"}}}
    final = {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "Hello"}]}}
    off = StreamParser(include_partial=False).feed(lines(delta, final))
    assert [e["type"] for e in off] == ["assistant_text"]
    on = StreamParser(include_partial=True).feed(lines(delta, final))
    assert [e["type"] for e in on] == ["assistant_delta", "assistant_text"]


def test_classification_distinguishes_failure_kinds():
    ok = StreamParser()
    ok.feed(lines(INIT, {"type": "result", "subtype": "success", "is_error": False, "result": "x"}))
    assert classify(0, ok, "", timed_out=False, cancelled=False)[0] == "ok"

    auth = StreamParser()
    auth.feed(lines(INIT, {"type": "result", "subtype": "success", "is_error": True, "result": "API Error: 401 {\"error\":{\"type\":\"authentication_error\"}}"}))
    assert classify(1, auth, "", timed_out=False, cancelled=False)[0] == "auth_error"

    model = StreamParser()
    model.feed(lines(INIT, {"type": "result", "subtype": "success", "is_error": True, "result": "model: fake not found", "api_error_status": 404}))
    assert classify(1, model, "", timed_out=False, cancelled=False)[0] == "model_error"

    resume = StreamParser()
    assert classify(1, resume, "No conversation found with session ID: abc", timed_out=False, cancelled=False)[0] == "resume_failed"

    transport = StreamParser()
    transport.feed(lines({"type": "system", "subtype": "api_retry", "attempt": 3, "error_status": None, "error": "ECONNREFUSED"}))
    assert classify(1, transport, "", timed_out=False, cancelled=False)[0] == "transport_error"

    agent = StreamParser()
    agent.feed(lines(INIT, {"type": "result", "subtype": "error_max_turns", "is_error": True, "result": ""}))
    assert classify(1, agent, "", timed_out=False, cancelled=False)[0] == "agent_error"

    assert classify(None, StreamParser(), "", timed_out=False, cancelled=True)[0] == "cancelled"
    assert classify(None, StreamParser(), "", timed_out=True, cancelled=False)[0] == "timeout"
    assert classify(None, StreamParser(), "", timed_out=False, cancelled=False)[0] == "spawn_error"


def test_build_argv_always_bypasses_permissions():
    from runner.claude_run import build_argv, claude_env
    for resume in (None, "11111111-2222-3333-4444-555555555555"):
        argv = build_argv(resume=resume, include_partial=False)
        assert "--dangerously-skip-permissions" in argv and argv[argv.index("--output-format") + 1] == "stream-json" and "--verbose" in argv
        assert ("--resume" in argv) == bool(resume)
        assert "--permission-prompts" not in argv and "--allowedTools" not in argv and "--disallowedTools" not in argv
    env = claude_env({"CLAUDECODE": "1", "PATH": "/bin"})
    assert env["CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS"] == "1" and "CLAUDECODE" not in env


def test_effort_is_passed_to_claude(monkeypatch):
    from msshared import effort
    from runner import claude_run
    seen = {}

    def fake_popen(argv, **kw):
        seen["argv"] = argv
        raise OSError("not spawned in tests")
    monkeypatch.setattr(claude_run.subprocess, "Popen", fake_popen)
    claude_run.run_claude("hi", cwd=".", resume=None, timeout_s=1, on_event=lambda e: None, effort="xhigh")
    assert seen["argv"][-2:] == ["--effort", "xhigh"]
    claude_run.run_claude("hi", cwd=".", resume=None, timeout_s=1, on_event=lambda e: None)
    assert "--effort" not in seen["argv"]
    assert effort.normalize(None) == "max" and effort.normalize("bogus") == "max" and effort.normalize("low") == "low"
