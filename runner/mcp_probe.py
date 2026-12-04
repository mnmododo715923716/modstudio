"""Real MCP stdio handshake: initialize -> notifications/initialized -> tools/list [-> tools/call].

Used at image build (seed manifest), by the self-check, and by admins:
    python -m runner.mcp_probe --server minecraft-dev [--call list_minecraft_versions --args '{}']
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time

PROTOCOL_VERSION = "2025-06-18"


class McpClient:
    def __init__(self, command: list[str], env: dict, timeout: float = 60.0):
        self.timeout = timeout
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     env=env, start_new_session=True)
        self._q: queue.Queue = queue.Queue()
        self._id = 0
        self.stderr: list[str] = []
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _read(self):
        for raw in iter(self.proc.stdout.readline, b""):
            try:
                self._q.put(json.loads(raw))
            except json.JSONDecodeError:
                self.stderr.append("[stdout noise] " + raw.decode("utf-8", "replace")[:300])
        self._q.put(None)

    def _read_err(self):
        for raw in iter(self.proc.stderr.readline, b""):
            self.stderr.append(raw.decode("utf-8", "replace").rstrip()[:500])
            del self.stderr[:-200]

    def _send(self, msg: dict) -> None:
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()

    def request(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        self._id += 1
        rid = self._id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        deadline = time.monotonic() + (timeout or self.timeout)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"MCP {method} timed out")
            try:
                msg = self._q.get(timeout=left)
            except queue.Empty:
                raise TimeoutError(f"MCP {method} timed out")
            if msg is None:
                raise ConnectionError(f"MCP server exited during {method}: {' | '.join(self.stderr[-5:])}")
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(f"MCP {method} error: {msg['error']}")
                return msg.get("result", {})
            # server-initiated requests (e.g. roots/list) get an empty answer
            if "method" in msg and "id" in msg:
                self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def close(self) -> None:
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(self.proc.pid, 9)
            except Exception:
                pass


def server_command(name: str, mcp_config: dict) -> tuple[list[str], dict]:
    s = mcp_config["servers"][name]
    env = dict(os.environ)
    env["JAVA_HOME"] = f"/opt/jdk/{s.get('java_major', 21)}"
    env["PATH"] = f"{env['JAVA_HOME']}/bin:" + env.get("PATH", "")
    env["CACHE_DIR"] = env.get("MODSTUDIO_MCP_CACHE", "/cache/mcp")
    env.update(s.get("env", {}))
    return [f"/opt/modstudio/npm/bin/{s['bin']}"], env


def probe(name: str, mcp_config: dict, call: str | None = None, call_args: dict | None = None,
          timeout: float = 90.0) -> dict:
    cmd, env = server_command(name, mcp_config)
    started = time.time()
    report: dict = {"server": name, "command": cmd, "ok": False}
    client = McpClient(cmd, env, timeout=timeout)
    try:
        init = client.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "modstudio-probe", "version": "1"},
        })
        client.notify("notifications/initialized")
        report["protocolVersion"] = init.get("protocolVersion")
        report["serverInfo"] = init.get("serverInfo")
        report["capabilities"] = init.get("capabilities")
        tools, cursor = [], None
        while True:
            res = client.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(res.get("tools", []))
            cursor = res.get("nextCursor")
            if not cursor:
                break
        report["tools"] = [{
            "name": t.get("name"),
            "description": (t.get("description") or "")[:400],
            "inputSchema": t.get("inputSchema"),
            "annotations": t.get("annotations"),
            "requiresUserInteraction": bool((t.get("_meta") or {}).get("requiresUserInteraction") or (t.get("annotations") or {}).get("requiresUserInteraction")),
        } for t in tools]
        if call:
            res = client.request("tools/call", {"name": call, "arguments": call_args or {}}, timeout=timeout)
            content = res.get("content") or []
            report["call"] = {
                "tool": call,
                "isError": bool(res.get("isError")),
                "content_types": [c.get("type") for c in content],
                "text": "\n".join(c.get("text", "") for c in content if c.get("type") == "text")[:4000],
            }
        report["ok"] = not (call and report["call"]["isError"])
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        client.close()
        report["stderr_tail"] = client.stderr[-15:]
        report["elapsed_s"] = round(time.time() - started, 2)
    return report


def game_test_status(manifest_tools: list[dict], server_cfg: dict) -> dict:
    names = {t["name"] for t in manifest_tools}
    configured = list(server_cfg.get("game_test_tools") or [])
    present = [n for n in configured if n in names]
    missing = [n for n in configured if n not in names]
    if not configured:
        reason = "所安装的 MCP 版本未配置/不提供游戏测试工具（config/mcp.json game_test_tools 为空）；需要接入提供游戏测试能力的 MCP 版本"
    elif missing:
        reason = f"已配置的游戏测试工具在 tools/list 中缺失: {missing}（MCP 版本/安装源不匹配）"
    else:
        reason = ""
    return {"configured": configured, "present": present, "missing": missing, "available": bool(present) and not missing, "reason": reason}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default="minecraft-dev")
    ap.add_argument("--config", default="/opt/modstudio/config/mcp.json")
    ap.add_argument("--call")
    ap.add_argument("--args", default="{}")
    ap.add_argument("--timeout", type=float, default=90.0)
    a = ap.parse_args()
    cfg = json.load(open(a.config, encoding="utf-8"))
    rep = probe(a.server, cfg, a.call, json.loads(a.args), a.timeout)
    rep["game_test"] = game_test_status(rep.get("tools", []), cfg["servers"][a.server])
    json.dump(rep, sys.stdout, ensure_ascii=False, indent=2)
    print()
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
