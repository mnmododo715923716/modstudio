"""Parser for `claude -p --output-format stream-json --verbose` output.

Tolerates partial lines, non-JSON noise and unknown event types. Produces
normalized platform events; never treats tool output or thinking as chat text.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

MCP_PREFIX = "mcp__"


def _summarize(value, limit: int = 600) -> str:
    if isinstance(value, str):
        s = value
    else:
        try:
            s = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            s = str(value)
    return s if len(s) <= limit else s[:limit] + "…"


def tool_result_parts(content) -> tuple[str, list[dict]]:
    """Split tool_result content into text and image blocks."""
    if isinstance(content, str):
        return content, []
    texts, images = [], []
    for block in content or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            texts.append(block.get("text", ""))
        elif block.get("type") == "image":
            images.append(block.get("source", {}))
    return "\n".join(texts), images


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict
    result_text: str | None = None
    is_error: bool | None = None
    images: list = field(default_factory=list)

    @property
    def is_mcp(self) -> bool:
        return self.name.startswith(MCP_PREFIX)

    def mcp_parts(self) -> tuple[str, str]:
        _, server, tool = (self.name.split("__", 2) + ["", ""])[:3]
        return server, tool


class StreamParser:
    def __init__(self, include_partial: bool = False):
        self.include_partial = include_partial
        self._buf = ""
        self.session_id: str | None = None
        self.session_ids: set[str] = set()
        self.init: dict | None = None
        self.result: dict | None = None
        self.texts: list[str] = []
        self.calls: dict[str, ToolCall] = {}
        self.message_ids: set[str] = set()  # API messages of this run (usage fallback via the transcript)
        self.api_errors: list[dict] = []
        self.noise_lines = 0
        self.unknown_types: set[str] = set()
        self._partial_text: dict[int, str] = {}

    # -- incremental input -------------------------------------------------
    def feed(self, chunk: str) -> list[dict]:
        self._buf += chunk
        out: list[dict] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            out.extend(self.feed_line(line))
        return out

    def flush(self) -> list[dict]:
        rest, self._buf = self._buf, ""
        return self.feed_line(rest) if rest.strip() else []

    def feed_line(self, line: str) -> list[dict]:
        line = line.strip()
        if not line:
            return []
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            self.noise_lines += 1
            return [{"type": "agent_noise", "line": line[:500]}]
        if not isinstance(ev, dict):
            self.noise_lines += 1
            return []
        return self._handle(ev)

    # -- event handling -----------------------------------------------------
    def _note_session(self, sid) -> None:
        if isinstance(sid, str) and sid:
            self.session_ids.add(sid)
            if self.session_id is None:
                self.session_id = sid

    def _handle(self, ev: dict) -> list[dict]:
        t = ev.get("type")
        self._note_session(ev.get("session_id"))
        if t == "system":
            sub = ev.get("subtype")
            if sub == "init":
                self.init = ev
                return [{
                    "type": "agent_init",
                    "session_id": ev.get("session_id"),
                    "model": ev.get("model"),
                    "permission_mode": ev.get("permissionMode"),
                    "cwd": ev.get("cwd"),
                    "claude_code_version": ev.get("claude_code_version"),
                    "api_key_source": ev.get("apiKeySource"),
                    "mcp_servers": ev.get("mcp_servers"),
                    "tools_count": len(ev.get("tools") or []),
                    "mcp_tools": [x for x in (ev.get("tools") or []) if isinstance(x, str) and x.startswith(MCP_PREFIX)],
                }]
            if sub == "api_retry":
                info = {k: ev.get(k) for k in ("attempt", "max_retries", "retry_delay_ms", "error_status", "error")}
                self.api_errors.append(info)
                return [{"type": "api_retry", **info}]
            if sub == "compact_boundary":
                return [{"type": "agent_compacted", "metadata": ev.get("compact_metadata")}]
            return [{"type": "agent_system", "subtype": sub}]
        if t == "assistant":
            msg = ev.get("message") or {}
            if isinstance(msg.get("id"), str):
                self.message_ids.add(msg["id"])
            out = []
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                bt = block.get("type")
                if bt == "text" and block.get("text", "").strip():
                    self.texts.append(block["text"])
                    out.append({"type": "assistant_text", "message_id": msg.get("id"), "text": block["text"]})
                elif bt == "tool_use":
                    call = ToolCall(block.get("id", ""), block.get("name", ""), block.get("input") or {})
                    self.calls[call.id] = call
                    out.append({"type": "tool_use", "id": call.id, "name": call.name, "is_mcp": call.is_mcp, "input": _summarize(call.input)})
                # thinking / redacted_thinking blocks are intentionally not surfaced
            if msg.get("error") or ev.get("error"):
                out.append({"type": "assistant_error", "error": _summarize(msg.get("error") or ev.get("error"))})
            return out
        if t == "user":
            msg = ev.get("message") or {}
            out = []
            content = msg.get("content")
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                tid = block.get("tool_use_id", "")
                text, images = tool_result_parts(block.get("content"))
                call = self.calls.get(tid)
                if call:
                    call.result_text = text
                    call.is_error = bool(block.get("is_error"))
                    call.images = images
                out.append({
                    "type": "tool_result",
                    "tool_use_id": tid,
                    "name": call.name if call else None,
                    "is_mcp": bool(call and call.is_mcp),
                    "is_error": bool(block.get("is_error")),
                    "content": _summarize(text, 1200),
                    "images": len(images),
                })
            return out
        if t == "result":
            self.result = ev
            return [{
                "type": "agent_result",
                "subtype": ev.get("subtype"),
                "is_error": bool(ev.get("is_error")),
                "result": ev.get("result"),
                "session_id": ev.get("session_id"),
                "num_turns": ev.get("num_turns"),
                "duration_ms": ev.get("duration_ms"),
                "total_cost_usd": ev.get("total_cost_usd"),
                "permission_denials": ev.get("permission_denials") or [],
                "api_error_status": ev.get("api_error_status"),
            }]
        if t == "stream_event":
            if not self.include_partial:
                return []
            inner = ev.get("event") or {}
            if inner.get("type") == "content_block_delta" and (inner.get("delta") or {}).get("type") == "text_delta":
                idx = inner.get("index", 0)
                self._partial_text[idx] = self._partial_text.get(idx, "") + inner["delta"].get("text", "")
                return [{"type": "assistant_delta", "index": idx, "text": inner["delta"].get("text", "")}]
            if inner.get("type") == "message_start":
                self._partial_text.clear()
            return []
        self.unknown_types.add(str(t))
        return [{"type": "agent_event_unknown", "raw_type": str(t)[:64]}]

    # -- summaries ------------------------------------------------------------
    @property
    def final_text(self) -> str:
        if self.result and isinstance(self.result.get("result"), str) and self.result["result"].strip():
            return self.result["result"]
        return self.texts[-1] if self.texts else ""

    def mcp_calls(self, server: str | None = None) -> list[ToolCall]:
        out = [c for c in self.calls.values() if c.is_mcp]
        if server:
            out = [c for c in out if c.mcp_parts()[0] == server]
        return out


AUTH_PATTERNS = re.compile(r"(401|403|authentication|invalid[ _-]?(x-)?api[ _-]?key|unauthori[sz]ed|permission_error|forbidden|OAuth|credit balance|billing)", re.I)
MODEL_PATTERNS = re.compile(r"(model[^\n]{0,40}(not found|does not exist|not available|unsupported)|invalid model|not_found_error|404)", re.I)
TRANSPORT_PATTERNS = re.compile(r"(ECONNREFUSED|ENOTFOUND|ETIMEDOUT|ECONNRESET|connection error|fetch failed|socket hang up|getaddrinfo|network|TLS|certificate|50[234]|overloaded|529)", re.I)
RESUME_MISSING = re.compile(r"(No conversation found|session.*not found|could not find session)", re.I)


def classify(exit_code: int | None, parser: StreamParser, stderr_tail: str, *, timed_out: bool, cancelled: bool) -> tuple[str, str]:
    """Return (outcome, detail). outcome in ok|cancelled|timeout|spawn_error|resume_failed|auth_error|model_error|transport_error|agent_error."""
    if cancelled:
        return "cancelled", "任务被取消"
    if timed_out:
        return "timeout", "Claude 运行超过时限"
    res = parser.result
    text = " ".join(filter(None, [
        (res or {}).get("result") if isinstance((res or {}).get("result"), str) else "",
        stderr_tail,
        " ".join(_summarize(e) for e in parser.api_errors[-3:]),
    ]))
    if res is None:
        if exit_code is None:
            return "spawn_error", "Claude 进程未能启动"
        if RESUME_MISSING.search(text):
            return "resume_failed", "会话无法恢复"
        if AUTH_PATTERNS.search(text):
            return "auth_error", "供应商鉴权失败（无 result 事件）"
        if TRANSPORT_PATTERNS.search(text) or parser.api_errors:
            return "transport_error", "与模型供应商通信失败（无 result 事件）"
        return "agent_error", f"Claude 退出码 {exit_code}，没有输出 result 事件"
    if not res.get("is_error") and res.get("subtype") == "success" and exit_code == 0:
        return "ok", ""
    if RESUME_MISSING.search(text):
        return "resume_failed", "会话无法恢复"
    status = res.get("api_error_status")
    if status in (401, 403) or AUTH_PATTERNS.search(text):
        return "auth_error", "模型供应商鉴权失败：检查 ANTHROPIC_AUTH_TOKEN / ANTHROPIC_API_KEY 与 Base URL"
    if status == 404 or MODEL_PATTERNS.search(text):
        return "model_error", "模型不可用：检查 ANTHROPIC_MODEL 及辅助模型配置"
    if (isinstance(status, int) and status >= 500) or TRANSPORT_PATTERNS.search(text):
        return "transport_error", "模型供应商连接/服务错误"
    return "agent_error", f"Claude 运行失败 ({res.get('subtype')})"
