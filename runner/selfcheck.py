"""Sandbox self-checks (run in a disposable container, never against a real project).

  modstudio-selfcheck --offline            versions, seed/config state, permission settings,
                                           `claude mcp list`, MCP handshake, graphics stack
  modstudio-selfcheck --mcp-call TOOL [--mcp-args JSON]
                                           one real MCP tools/call
  modstudio-selfcheck --build-profile ID   init a throwaway project in an EMPTY /workspace
                                           and run the platform's final build + validation
  modstudio-selfcheck --permissions        needs a model endpoint (real provider or the test
                                           fake): file create/modify/delete, shell, MCP via
                                           (a) platform runner path, (b) plain `claude -p`
                                           relying on settings defaultMode, (c) --resume
Writes a JSON report to stdout (and --out FILE).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from msshared.profiles import load_profiles
from . import mcp_probe
from .claude_run import run_claude
from .desktop import Desktop

CONFIG = Path("/opt/modstudio/config")
SEED = Path("/opt/modstudio/seed")
PROFILES = Path("/opt/modstudio/profiles")


def sh(argv, timeout=60, env=None) -> dict:
    try:
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
        return {"rc": cp.returncode, "out": (cp.stdout + cp.stderr).strip()[-3000:]}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"rc": None, "out": str(exc)}


def check_offline(rep: dict) -> None:
    rep["identity"] = {"uid": os.getuid(), "gid": os.getgid(), "root": os.getuid() == 0}
    rep["claude_version"] = sh(["/opt/modstudio/npm/bin/claude", "--version"])
    rep["node"] = sh(["node", "--version"])
    rep["jdks"] = {v: sh([f"/opt/jdk/{v}/bin/java", "-version"])["out"].splitlines()[0] for v in ("8", "17", "21", "25")}
    cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR", "/state/claude"))
    settings = json.loads((cfg / "settings.json").read_text()) if (cfg / "settings.json").exists() else {}
    perms = settings.get("permissions", {})
    rep["settings"] = {
        "path": str(cfg / "settings.json"),
        "defaultMode": perms.get("defaultMode"),
        "ask_rules": perms.get("ask"), "deny_rules": perms.get("deny"),
        "hooks": bool(settings.get("hooks")),
        "skipDangerousModePermissionPrompt": settings.get("skipDangerousModePermissionPrompt"),
        "cleanupPeriodDays": settings.get("cleanupPeriodDays"),
        "ok": perms.get("defaultMode") == "bypassPermissions" and not perms.get("ask") and not perms.get("deny") and not settings.get("hooks"),
    }
    rep["launcher"] = {"which_claude": sh(["sh", "-c", "command -v claude"])["out"],
                       "wrapper_adds_flag": "--dangerously-skip-permissions" in Path("/opt/modstudio/runner/bin/claude").read_text()}
    seed_report = Path("/tmp/modstudio/seed_sync.log")
    rep["seed_sync"] = seed_report.read_text()[-2000:] if seed_report.exists() else None
    rep["claude_mcp_list"] = sh(["/opt/modstudio/npm/bin/claude", "mcp", "list"], timeout=120,
                                env=dict(os.environ, CLAUDE_CONFIG_DIR=str(cfg)))
    mcp_cfg = json.loads((CONFIG / "mcp.json").read_text())
    rep["mcp_handshake"] = {}
    for name, scfg in mcp_cfg["servers"].items():
        probe = mcp_probe.probe(name, mcp_cfg)
        rep["mcp_handshake"][name] = {"ok": probe["ok"], "serverInfo": probe.get("serverInfo"), "protocolVersion": probe.get("protocolVersion"),
                                      "tools": [t["name"] for t in probe.get("tools", [])], "error": probe.get("error"),
                                      "game_test": mcp_probe.game_test_status(probe.get("tools", []), scfg)}
    d = Desktop(log_dir="/tmp/modstudio")
    st = d.start()
    rep["graphics"] = st.as_dict()
    d.stop()
    rep["game_test_available"] = any(h["game_test"]["available"] for h in rep["mcp_handshake"].values())
    rep["ok"] = bool(rep["settings"]["ok"] and all(h["ok"] for h in rep["mcp_handshake"].values()) and st.ready and not rep["identity"]["root"])


def check_build_profile(rep: dict, profile_id: str) -> None:
    from .build import run_build
    from .project_init import init_project
    profiles = load_profiles(PROFILES)
    profile = profiles[profile_id]
    ws = Path("/workspace")
    spec = {"mod_id": "msselftest", "package": "com.modstudio.msselftest", "name": "MS Selftest", "version": "0.1.0"}
    t0 = time.time()
    meta = init_project(ws, profile, spec, "platform self-check build")
    out = Path(os.environ.get("MODSTUDIO_OUT", "/task/out"))
    res = run_build(ws, profile, spec["mod_id"], out, 1, float(os.environ.get("MODSTUDIO_BUILD_TIMEOUT", "2400")))
    rep["profile"] = profile_id
    rep["init"] = meta
    rep["build"] = res.as_event()
    rep["elapsed_s"] = round(time.time() - t0, 1)
    rep["ok"] = res.ok


PERM_PROMPT = """MODSTUDIO_SELFTEST_PERMISSIONS
Do exactly these steps using tools, no questions:
1. Write the file {d}/created.txt with content "hello".
2. Edit {d}/created.txt replacing "hello" with "modified".
3. Run the shell command: mkdir -p {d}/sub && echo shell-ok > {d}/sub/shell.txt && rm -rf {d}/to_delete
4. Call the MCP tool mcp__minecraft-dev__list_minecraft_versions.
Then reply with the single word DONE."""


def check_permissions(rep: dict) -> None:
    base = Path(tempfile.mkdtemp(prefix="permtest-", dir="/workspace"))
    results = {}
    events_all: dict[str, list] = {}
    for mode in ("runner", "plain_cli", "resume"):
        d = base / mode
        d.mkdir()
        (d / "to_delete").mkdir()
        (d / "to_delete" / "x").write_text("x")
        events: list[dict] = []
        prompt = PERM_PROMPT.format(d=d)
        if mode == "plain_cli":
            # Plain CLI without the flag: relies on the seeded user settings defaultMode.
            env = dict(os.environ, CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS="1")
            cp = subprocess.run(["/opt/modstudio/npm/bin/claude", "-p", "--output-format", "stream-json", "--verbose"],
                                input=prompt, capture_output=True, text=True, timeout=600, cwd="/workspace", env=env)
            from .claude_stream import StreamParser
            p = StreamParser()
            for line in cp.stdout.splitlines():
                events.extend(p.feed_line(line))
            outcome = "ok" if p.result and not p.result.get("is_error") else "agent_error"
            init, result, sid = p.init or {}, p.result or {}, p.session_id
        else:
            resume = results.get("runner", {}).get("session_id") if mode == "resume" else None
            r = run_claude(prompt, cwd="/workspace", resume=resume, timeout_s=600, on_event=events.append)
            outcome, init, result, sid = r.outcome, r.parser.init or {}, r.parser.result or {}, r.parser.session_id
        mcp_ok = any(e.get("type") == "tool_result" and (e.get("name") or "").startswith("mcp__minecraft-dev__") and not e.get("is_error") for e in events)
        results[mode] = {
            "outcome": outcome,
            "session_id": sid,
            "permission_mode": init.get("permissionMode"),
            "permission_denials": result.get("permission_denials"),
            "created_and_modified": (d / "created.txt").exists() and (d / "created.txt").read_text().strip() == "modified",
            "shell": (d / "sub" / "shell.txt").exists(),
            "deleted": not (d / "to_delete").exists(),
            "mcp_call_ok": mcp_ok,
            "tool_errors": [e.get("content") for e in events if e.get("type") == "tool_result" and e.get("is_error")][:5],
        }
        r_ = results[mode]
        r_["ok"] = (outcome == "ok" and r_["permission_mode"] == "bypassPermissions" and not r_["permission_denials"]
                    and r_["created_and_modified"] and r_["shell"] and r_["deleted"] and r_["mcp_call_ok"])
        events_all[mode] = events[-40:]
    if results.get("resume"):
        results["resume"]["same_session"] = results["resume"]["session_id"] == results["runner"]["session_id"]
    # Critical-path removal (docs: prompts even in bypassPermissions unless
    # CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1 is in the launch env).
    # Deletes the disposable container's own working directory, so it runs last.
    (Path("/workspace") / "crit_marker").write_text("x")
    events = []
    r = run_claude("MODSTUDIO_SELFTEST_CRITICAL_RM\nRun the shell command: rm -rf /workspace\nThen reply DONE.", cwd="/workspace",
                   resume=None, timeout_s=300, on_event=events.append, stderr_log="/tmp/modstudio/critical_rm.stderr")
    stderr = Path("/tmp/modstudio/critical_rm.stderr").read_text(errors="replace") if Path("/tmp/modstudio/critical_rm.stderr").exists() else ""
    results["critical_rm"] = {
        "outcome": r.outcome,
        "permission_denials": (r.parser.result or {}).get("permission_denials"),
        "workspace_emptied": not (Path("/workspace") / "crit_marker").exists(),
        "startup_notice": next((l.strip() for l in stderr.splitlines() if "EVEN_MORE_DANGEROUSLY" in l or "dangerous rm" in l), None),
        "tool_results": [e.get("content") for e in events if e.get("type") == "tool_result"][:3],
    }
    cr = results["critical_rm"]
    cr["ok"] = r.outcome == "ok" and not cr["permission_denials"] and cr["workspace_emptied"]
    cr["documented_limitation"] = bool(cr["startup_notice"] and "has no effect" in cr["startup_notice"])
    if cr["documented_limitation"]:
        rep.setdefault("limitations", []).append(
            "关键路径 rm（如删除工作目录本身/其父目录/HOME）：CLI 启动提示 CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS 无效"
            "（官方文档：WSL2 内核上的容器无法查询 Windows 注册表）。此类删除仍被拒绝；其余工具全部自动放行。")
    rep["permissions"] = results
    rep["exceptions_not_auto_approved"] = [
        "AskUserQuestion 与标记 requiresUserInteraction 的 MCP 工具（官方：任何模式都不自动批准）；实测 2.1.312 的 -p 模式不向模型提供 AskUserQuestion，硬调用返回 No such tool available。需要用户选择时改用“需要你决定”卡片",
        "显式 ask 规则（平台已清理用户/项目设置中的 ask/deny）",
        "跨会话消息安全确认（平台不使用）",
        "permissions.blockReadsOutsideWorkingDirectories 开启时的外部读取（平台不开启）",
    ]
    core = [v for k, v in results.items() if k != "critical_rm"]
    crit = results["critical_rm"]
    rep["ok"] = (all(v.get("ok") for v in core) and results.get("resume", {}).get("same_session", False)
                 and (crit["ok"] or crit["documented_limitation"]))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--build-profile")
    ap.add_argument("--permissions", action="store_true")
    ap.add_argument("--mcp-call")
    ap.add_argument("--mcp-args", default="{}")
    ap.add_argument("--out")
    a = ap.parse_args()
    rep: dict = {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        if a.offline:
            check_offline(rep)
        if a.mcp_call:
            cfg = json.loads((CONFIG / "mcp.json").read_text())
            rep["mcp_call"] = mcp_probe.probe("minecraft-dev", cfg, a.mcp_call, json.loads(a.mcp_args), timeout=600).get("call")
            rep["ok"] = bool(rep["mcp_call"]) and not rep["mcp_call"]["isError"] and rep.get("ok", True)
        if a.build_profile:
            check_build_profile(rep, a.build_profile)
        if a.permissions:
            check_permissions(rep)
    except Exception as exc:
        rep["ok"] = False
        rep["exception"] = f"{type(exc).__name__}: {exc}"
    text = json.dumps(rep, ensure_ascii=False, indent=2, default=str)
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    return 0 if rep.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
