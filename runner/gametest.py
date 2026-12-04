"""Record and evaluate the provided MCP's game-test calls (no test logic of our own).

The verdict comes only from the MCP's real tool results: is_error, an explicit
boolean field in a JSON result, or admin-configured pass/fail regexes. A Claude
sentence such as "test passed" is never evidence.
"""
from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path

from .claude_stream import ToolCall

PASS_KEYS = ("passed", "success", "ok")
SCREENSHOT_TOOLS = ("screenshot", "screenshot_to_file")
MAX_IMAGE = 8 * 1024 * 1024
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp")
DATA_URL = re.compile(r"data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=]+)")


def is_blank_image(raw: bytes) -> bool | None:
    """True when every pixel has the same colour (e.g. the bridge's all-black readback); None if undecodable."""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as im:
            return all(lo == hi for lo, hi in im.convert("RGB").getextrema())
    except Exception:
        return None


def chat_lines(game_log: str | None, limit: int = 30) -> list[str]:
    """The game's own [CHAT] log lines: where command output lands when commands are typed in chat."""
    return [l.strip()[-300:] for l in (game_log or "").splitlines() if "[CHAT]" in l][-limit:]


def agent_notes(server_cfg: dict) -> list[str]:
    """Admin-written notes on the game-test MCP's known limitations, with {game_log} filled in."""
    log = server_cfg.get("game_log") or "~/.minecraft/logs/latest.log"
    return [str(n).replace("{game_log}", log) for n in server_cfg.get("agent_notes") or []]


def _screenshot_file(text: str, roots: list[Path]) -> Path | None:
    """The image a screenshot_to_file call wrote, if it names one inside the sandbox's allowed roots."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        data = None
    paths = [data.get(k) for k in ("path", "file") if isinstance(data, dict) and isinstance(data.get(k), str)]
    paths += re.findall(r"(/[^\s\"']+\.(?:png|jpe?g|webp))", text or "", re.I)
    for raw in paths:
        try:
            p = Path(raw).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if (p.suffix.lower() in IMAGE_EXT and p.is_file() and p.stat().st_size <= MAX_IMAGE
                and any(p.is_relative_to(r) for r in roots)):
            return p
    return None


def _json_verdict(text: str) -> bool | None:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if isinstance(data, dict):
        for k in PASS_KEYS:
            if isinstance(data.get(k), bool):
                return data[k]
        if isinstance(data.get("status"), str):
            s = data["status"].lower()
            if s in ("passed", "pass", "success", "succeeded"):
                return True
            if s in ("failed", "fail", "error", "crashed"):
                return False
    return None


def _apply_rule(records: list[dict], rule: dict, game_log: str | None, mod_id: str | None) -> dict:
    """Admin rule over the MCP's real results and the log of the game it launched."""
    fail = rule.get("fail_regex") or ""
    for r in records:
        if fail and re.search(fail, r["text"]):
            return {"status": "failed", "reason": f"MCP 返回内容匹配失败规则（{r['tool']}）", "calls": records}
    # Known non-errors written in crash-report form (Forge 1.7.10 SplashProgress prints system specs as
    # "---- Minecraft Crash Report ---- ... Loading screen debug info ... THIS IS NOT A ERROR").
    checked_log = re.sub(rule["ignore_in_game_log"], "[ignored]", game_log) if game_log and rule.get("ignore_in_game_log") else game_log
    if fail and checked_log and (m := re.search(fail, checked_log)):
        return {"status": "failed", "reason": f"游戏日志显示加载/运行错误：{m.group(0)[:120]}", "calls": records}
    env_re = rule.get("environment_regex") or ""
    if env_re and game_log and (m := re.search(env_re, game_log)):
        # The game could not start in this sandbox: an environment fault, never the mod's fault.
        return {"status": "error", "reason": f"游戏测试环境故障（与模组无关）：{m.group(0)[:120]}", "calls": records}
    texts = {**(rule.get("require_text") or {})}
    if rule.get("status_regex"):
        texts.setdefault("get_minecraft_status", rule["status_regex"])
    missing, errored, blank_groups = [], [], []
    for group in rule["require"]:
        # A uniform (blank) screenshot proves nothing about what is on screen.
        ok = [r for r in records if r["tool"] in group and r["completed"] and not r["is_error"] and not r.get("blank")
              and (r["tool"] not in texts or re.search(texts[r["tool"]], r["text"]))]
        if not ok and any(r["tool"] in group and r.get("blank") for r in records):
            blank_groups.append("/".join(group))
        if not ok:
            (errored if any(r["tool"] in group for r in records) else missing).append("/".join(group))
    if missing:
        return {"status": "not_executed", "reason": f"缺少必需的 MCP 步骤：{', '.join(missing)}", "calls": records}
    if errored:
        # e.g. the bridge never reported connected=true: we cannot attribute that to the mod.
        hint = f"；其中截图为纯色空白图，不计为有效观察：{', '.join(blank_groups)}" if blank_groups else ""
        return {"status": "error", "reason": f"必需的 MCP 步骤没有得到有效结果：{', '.join(errored)}（游戏未就绪或 MCP 工具出错{hint}）", "calls": records}
    if rule.get("require_game_log"):
        if not game_log:
            return {"status": "error", "reason": "未取得 MCP 所启动游戏的日志，无法确认本模组已加载", "calls": records}
        pattern = rule["require_game_log"].replace("{mod_id}", re.escape(mod_id or ""))
        if not re.search(pattern, game_log):
            return {"status": "failed", "reason": f"游戏已由 MCP 启动并就绪，但游戏日志中没有加载本模组（{mod_id}）的记录", "calls": records}
    return {"status": "passed", "reason": "按管理员配置的规则：游戏由 MCP 启动并连接，观察结果成功返回，游戏日志显示本模组已加载，且无崩溃或加载错误", "calls": records}


def evaluate(calls: list[ToolCall], server: str, test_tools: list[str], pass_regex: str = "", fail_regex: str = "",
             evidence_dir: Path | None = None, rule: dict | None = None, crash_reports: list[str] | None = None,
             game_log: str | None = None, mod_id: str | None = None, file_roots: list[Path] | None = None) -> dict:
    roots = [Path(r).expanduser().resolve() for r in (file_roots if file_roots is not None else ["~", "/tmp", "/workspace"])]
    relevant = [c for c in calls if c.is_mcp and c.mcp_parts()[0] == server and c.mcp_parts()[1] in test_tools]
    records = []
    for i, c in enumerate(relevant):
        files, images = [], []
        tool = c.mcp_parts()[1]
        for img in c.images:
            if img.get("type") == "base64" and img.get("data"):
                raw = base64.b64decode(img["data"], validate=False)
                if len(raw) <= MAX_IMAGE:
                    ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}.get(img.get("media_type"), "bin")
                    images.append((ext, raw))
        if tool == "screenshot_to_file" and not c.is_error and (p := _screenshot_file(c.result_text or "", roots)):
            images.append((p.suffix.lower().lstrip(".").replace("jpeg", "jpg"), p.read_bytes()))
        text = c.result_text
        if tool in SCREENSHOT_TOOLS and text:
            # minecraft-mod-mcp returns the PNG as a data URL inside its JSON text, not as an image block.
            for m in DATA_URL.finditer(text):
                raw = base64.b64decode(m.group(2), validate=False)
                if len(raw) <= MAX_IMAGE:
                    images.append(({"jpeg": "jpg"}.get(m.group(1), m.group(1)), raw))
            text = DATA_URL.sub(lambda m: f"data:image/{m.group(1)};base64,<{len(m.group(2))} chars, saved as image evidence>", text)
        blank = None
        if tool in SCREENSHOT_TOOLS and images:
            verdicts = [is_blank_image(raw) for _, raw in images]
            blank = all(v is True for v in verdicts)
        if evidence_dir is not None:
            evidence_dir.mkdir(parents=True, exist_ok=True)
            (evidence_dir / f"{i:02d}-{c.mcp_parts()[1]}.json").write_text(json.dumps(
                {"tool": c.name, "input": c.input, "is_error": c.is_error, "text": text}, ensure_ascii=False, indent=2), encoding="utf-8")
            files.append(f"{i:02d}-{c.mcp_parts()[1]}.json")
            for j, (ext, raw) in enumerate(images):
                name = f"{i:02d}-{tool}-{j}.{ext}"
                (evidence_dir / name).write_bytes(raw)
                files.append(name)
        rec = {"tool": tool, "input": c.input, "is_error": c.is_error,
               "completed": c.result_text is not None, "text": (text or "")[:4000], "files": files}
        if blank is not None:
            rec["blank"] = blank
        records.append(rec)
    if crash_reports:
        return {"status": "failed", "reason": f"MCP 启动的游戏写出了崩溃报告：{', '.join(crash_reports)[:300]}", "calls": records}
    if not relevant:
        return {"status": "not_executed", "reason": "Claude 没有调用 MCP 游戏测试工具", "calls": []}
    if rule and rule.get("require"):
        return _apply_rule(records, rule, game_log, mod_id)
    last = records[-1]
    if any(not r["completed"] for r in records):
        return {"status": "error", "reason": "MCP 游戏测试调用未返回结果", "calls": records}
    if last["is_error"]:
        return {"status": "failed", "reason": "MCP 测试工具返回错误", "calls": records}
    if fail_regex and re.search(fail_regex, last["text"]):
        return {"status": "failed", "reason": "MCP 结果匹配失败规则", "calls": records}
    if pass_regex:
        ok = bool(re.search(pass_regex, last["text"]))
        return {"status": "passed" if ok else "failed", "reason": "按管理员配置的通过规则判定", "calls": records}
    verdict = _json_verdict(last["text"])
    if verdict is True:
        return {"status": "passed", "reason": "MCP 返回的结构化结果为通过", "calls": records}
    if verdict is False:
        return {"status": "failed", "reason": "MCP 返回的结构化结果为失败", "calls": records}
    return {"status": "completed_unjudged", "reason": "MCP 已完成调用，但结果没有可机读的通过/失败字段且未配置判定规则；不视为已验证", "calls": records}
