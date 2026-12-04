"""Admin-triggered provider compatibility check (calls the paid model; never run by health checks).

Verifies what Claude Code needs from an Anthropic-compatible endpoint:
  1. POST /v1/messages (non-streaming)
  2. streaming SSE event sequence (message_start … content_block_delta … message_stop)
  3. tool_use → tool_result round trip
  4. image input (optional; needed only if the MCP returns images the model must read)
  5. the auxiliary model the CLI uses for background calls, if different
"""
from __future__ import annotations

import base64
import json
import struct
import time
import zlib

import httpx

from .config import ProviderConfig, redact, task_container_env

ANTHROPIC_VERSION = "2023-06-01"


def _headers(pc: ProviderConfig) -> dict:
    h = {"anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
    if pc.auth_mode == "auth_token":
        h["authorization"] = f"Bearer {pc.credential}"
    elif pc.auth_mode == "api_key":
        h["x-api-key"] = pc.credential
    return h


def _red_png() -> str:
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * 16 for _ in range(16))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    return base64.b64encode(png).decode()


def run_check(env: dict | None = None, include_image: bool = True, timeout: float = 90.0) -> dict:
    container_env, pc = task_container_env(env)
    report: dict = {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "provider": pc.masked(), "steps": {}, "ok": False}
    if pc.errors:
        report["error"] = "配置错误，未发送请求"
        return report
    base = (pc.base_url or "https://api.anthropic.com").rstrip("/")
    url = f"{base}/v1/messages"
    model = pc.model or "claude-sonnet-4-5"
    hdr = _headers(pc)
    steps = report["steps"]

    def post(body: dict) -> dict:
        t0 = time.time()
        r = client.post(url, headers=hdr, json=body)
        info = {"status": r.status_code, "ms": int((time.time() - t0) * 1000)}
        try:
            info["body"] = r.json()
        except ValueError:
            info["body"] = {"raw": r.text[:500]}
        return info

    with httpx.Client(timeout=timeout) as client:
        try:
            r = post({"model": model, "max_tokens": 32, "messages": [{"role": "user", "content": "Reply with the single word OK."}]})
            text = "".join(b.get("text", "") for b in r["body"].get("content", []) if isinstance(b, dict))
            steps["messages"] = {"ok": r["status"] == 200 and bool(text), "status": r["status"], "ms": r["ms"], "reply": text[:80],
                                 "error": None if r["status"] == 200 else r["body"]}
        except httpx.HTTPError as exc:
            steps["messages"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            report["error"] = "无法连接供应商"
            return json.loads(redact(json.dumps(report, ensure_ascii=False)))

        # streaming
        try:
            seen, text = [], ""
            with client.stream("POST", url, headers=hdr, json={"model": model, "max_tokens": 32, "stream": True,
                                                               "messages": [{"role": "user", "content": "Count: one two three"}]}) as resp:
                for line in resp.iter_lines():
                    if line.startswith("event:"):
                        seen.append(line[6:].strip())
                    elif line.startswith("data:"):
                        try:
                            d = json.loads(line[5:])
                            if d.get("type") == "content_block_delta":
                                text += d.get("delta", {}).get("text", "")
                        except ValueError:
                            pass
                status = resp.status_code
            need = ["message_start", "content_block_start", "content_block_delta", "message_stop"]
            steps["streaming"] = {"ok": status == 200 and all(n in seen for n in need), "status": status, "events": sorted(set(seen)), "text": text[:80]}
        except httpx.HTTPError as exc:
            steps["streaming"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        # tool use round trip
        tool = {"name": "get_marker", "description": "Returns the secret marker string.", "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}}
        msgs = [{"role": "user", "content": "Call get_marker with key 'alpha', then tell me the marker."}]
        # Claude Code relies on automatic tool choice; some models reject forced tool_choice
        # (observed: "does not support forced tool_choice; use auto or none"), so test auto.
        r1 = post({"model": model, "max_tokens": 400, "tools": [tool], "tool_choice": {"type": "auto"}, "messages": msgs})
        tu = next((b for b in r1["body"].get("content", []) if isinstance(b, dict) and b.get("type") == "tool_use"), None)
        tool_ok = False
        if r1["status"] == 200 and tu:
            msgs += [{"role": "assistant", "content": r1["body"]["content"]},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tu["id"], "content": "MARKER-7319"}]}]
            r2 = post({"model": model, "max_tokens": 100, "tools": [tool], "messages": msgs})
            reply = "".join(b.get("text", "") for b in r2["body"].get("content", []) if isinstance(b, dict))
            tool_ok = r2["status"] == 200 and "7319" in reply
            steps["tool_use"] = {"ok": tool_ok, "tool_input": tu.get("input"), "stop_reason": r1["body"].get("stop_reason"), "followup": reply[:120], "status2": r2["status"]}
        else:
            steps["tool_use"] = {"ok": False, "status": r1["status"], "error": r1["body"] if r1["status"] != 200 else "模型没有返回 tool_use 块"}

        if include_image:
            r = post({"model": model, "max_tokens": 30, "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _red_png()}},
                {"type": "text", "text": "What single color fills this image? Answer with one English word."}]}]})
            reply = "".join(b.get("text", "") for b in r["body"].get("content", []) if isinstance(b, dict))
            steps["image_input"] = {"ok": r["status"] == 200 and "red" in reply.lower(), "status": r["status"], "reply": reply[:60],
                                    "note": "仅当 MCP 返回需要模型理解的图像时必需"}

        aux = container_env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL")
        if aux and aux != model:
            r = post({"model": aux, "max_tokens": 16, "messages": [{"role": "user", "content": "Reply OK"}]})
            steps["aux_model"] = {"ok": r["status"] == 200, "model": aux, "status": r["status"]}
        else:
            steps["aux_model"] = {"ok": True, "model": aux or model, "note": "辅助模型与主模型相同"}

    required = ("messages", "streaming", "tool_use", "aux_model")
    report["ok"] = all(steps.get(k, {}).get("ok") for k in required)
    report["claude_code_compatible"] = report["ok"]
    return json.loads(redact(json.dumps(report, ensure_ascii=False, default=str)))
