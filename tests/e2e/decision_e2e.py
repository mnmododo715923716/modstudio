#!/usr/bin/env python3
"""End-to-end check of “需要你决定” with the real web, supervisor, task container and Claude Code CLI;
the model is tests/fake_anthropic.py ([[FAKE:DECIDE]] ends with a decision block, [[FAKE:ASK]] calls
AskUserQuestion). The card is checked in headless Chrome/Edge at a phone viewport.
  python tests/e2e/decision_e2e.py --env-file ITEST.env --admin-password-file admin.pw --out DIR
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_e2e import Client, Supervisor, create, events, log, wait_task  # noqa: E402
from ui_check import ANDROID_UA, BROWSERS, Page  # noqa: E402

RESULTS: dict = {}
RUN = int(time.time()) % 1000000  # unique Mod IDs per run


def check(name, ok, **details):
    RESULTS[name] = {"ok": bool(ok), **details}
    log("PASS" if ok else "FAIL", name, json.dumps(details, ensure_ascii=False, default=str)[:500])


def decision_scenario(cl, name, mod_id, marker):
    a, _ = create(cl, name, mod_id, "forge-1.20.1", f"{marker} 做一台矿石加工机")
    t = wait_task(cl, a["task_id"], timeout=900)
    evs = events(cl, a["task_id"])
    types = [e["type"] for e in evs]
    cards = [m for m in cl.get(f"/api/projects/{a['project_id']}/messages") if (m.get("meta") or {}).get("decision")]
    check(f"{marker}: task ends as needs_decision without building", t["state"] == "needs_decision" and "build_result" not in types
          and "game_test_result" not in types, state=t["state"], label=t.get("state_label"))
    check(f"{marker}: one decision card", len(cards) == 1, decision=cards[0]["meta"]["decision"] if cards else None)
    return a, t, evs, cards


async def browser_flow(base, user, pw, pid, out: Path):
    browser = next(p for p in BROWSERS if Path(p).exists())
    proc = subprocess.Popen([browser, "--headless=new", "--remote-debugging-port=9334", f"--user-data-dir={tempfile.mkdtemp(prefix='msdec-')}",
                             "--no-first-run", "--disable-gpu", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try:
                tabs = json.load(urllib.request.urlopen("http://127.0.0.1:9334/json"))
                break
            except OSError:
                time.sleep(0.2)
        ws_url = next(t["webSocketDebuggerUrl"] for t in tabs if t["type"] == "page")
        async with websockets.connect(ws_url, max_size=64 * 1024 * 1024) as ws:
            pg = Page(ws)
            pump = asyncio.create_task(pg.pump())
            for m in ("Runtime.enable", "Log.enable", "Page.enable"):
                await pg.cmd(m)
            await pg.cmd("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=2, mobile=True)
            await pg.cmd("Emulation.setUserAgentOverride", userAgent=ANDROID_UA)

            async def shot(name):
                await asyncio.sleep(0.8)
                await pg.js("document.querySelector('.decision') && document.querySelector('.decision').scrollIntoView({block: 'center'})")
                png = await pg.cmd("Page.captureScreenshot", format="png")
                (out / f"{name}.png").write_bytes(base64.b64decode(png["data"]))

            await pg.cmd("Page.navigate", url=base + "/#/login")
            await pg.wait_for("document.querySelector('form input')")
            await pg.js(f"""(() => {{ const i = document.querySelectorAll('form input'); i[0].value = {json.dumps(user)}; i[1].value = {json.dumps(pw)};
                          document.querySelector('form').requestSubmit(); return true; }})()""")
            await pg.wait_for("location.hash === '#/projects'")
            await pg.js(f"location.hash = '#/p/{pid}/chat'")
            shown = await pg.wait_for("document.querySelector('.decision .decision-option')")
            card = await pg.js("""(() => { const c = document.querySelector('.decision'); return {
                title: c.querySelector('.decision-title').textContent, question: c.querySelector('.decision-q').textContent,
                options: [...c.querySelectorAll('.decision-option')].map(b => ({text: b.innerText, disabled: b.disabled})),
                recommended: c.querySelectorAll('.decision-option .badge').length,
                noHScroll: document.documentElement.scrollWidth <= window.innerWidth,
                rawBlockVisible: document.getElementById('app').innerText.includes('modstudio-decision') }; })()""")
            await shot("decision-01-card")
            check("browser: card shown with enabled options", shown and card["options"] and not any(o["disabled"] for o in card["options"]), card=card)
            check("browser: decision block markup not shown as text, no horizontal scroll", not card["rawBlockVisible"] and card["noHScroll"])
            await pg.js("document.querySelector('.decision .decision-option').click()")
            chosen = await pg.wait_for("document.querySelector('.decision').innerText.includes('已选择')", timeout=20)
            disabled = await pg.js("[...document.querySelectorAll('.decision .decision-option')].every(b => b.disabled)")
            await shot("decision-02-chosen")
            check("browser: click submits the choice and locks the card", chosen and disabled)
            await pg.cmd("Page.reload")
            await pg.wait_for("document.querySelector('.decision')")
            after = await pg.js("""(() => { const c = document.querySelector('.decision'); return { text: c.innerText,
                allDisabled: [...c.querySelectorAll('button, textarea')].every(b => b.disabled) }; })()""")
            await shot("decision-03-after-reload")
            check("browser: after reload the card reads as answered", "已回答" in after["text"] and after["allDisabled"], card=after["text"][-80:])
            pump.cancel()
            check("browser: no JS errors", not pg.errors, errors=pg.errors)
    finally:
        proc.terminate()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", required=True)
    ap.add_argument("--admin-password-file", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    env = dict(line.split("=", 1) for line in Path(a.env_file).read_text(encoding="utf-8").splitlines() if "=" in line and not line.startswith("#"))
    base = f"http://127.0.0.1:{env.get('MODSTUDIO_PORT', '8000')}"
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    pw = Path(a.admin_password_file).read_text(encoding="utf-8").strip()
    sup = Supervisor(a.env_file, str(out / "supervisor.log"))
    sup.start()
    try:
        cl = Client(base, "admin", pw)
        proj, t1, evs1, cards = decision_scenario(cl, "Decide Mod", f"decide{RUN}", "[[FAKE:DECIDE]]")
        check("[[FAKE:DECIDE]]: chat text has the block removed",
              any("能源方式需要你来定" in m["content"] and "modstudio-decision" not in m["content"]
                  for m in cl.get(f"/api/projects/{proj['project_id']}/messages") if m["role"] == "assistant"))
        _, _, _, ask_cards = decision_scenario(cl, "Ask Mod", f"ask{RUN}", "[[FAKE:ASK]]")
        check("[[FAKE:ASK]]: card comes from the AskUserQuestion call", bool(ask_cards) and ask_cards[0]["meta"]["decision"]["source"] == "ask_user_question")
        sid1 = next((e["data"].get("session_id") for e in evs1 if e["type"] == "agent_end"), None)
        asyncio.run(browser_flow(base, "admin", pw, proj["project_id"], out))
        tasks = cl.get(f"/api/projects/{proj['project_id']}/tasks")
        nxt = tasks[0] if tasks and tasks[0]["id"] != proj["task_id"] else None
        check("answer became the next task's requirement", nxt is not None and "我的决定：电力" in (nxt or {}).get("prompt", ""),
              prompt=(nxt or {}).get("prompt"))
        if nxt:
            deadline = time.time() + 300
            resume = None
            while time.time() < deadline and resume is None:
                resume = next((e["data"].get("resume") for e in events(cl, nxt["id"]) if e["type"] == "agent_start"), None)
                time.sleep(3)
            check("next task resumes the same Claude session", sid1 and resume == sid1, first_session=sid1, resumed=resume)
            cl.post(f"/api/tasks/{nxt['id']}/cancel")
            wait_task(cl, nxt["id"], timeout=600)
    finally:
        sup.stop()
    ok = all(r["ok"] for r in RESULTS.values())
    (out / "decision-report.json").write_text(json.dumps({"ok": ok, "checks": RESULTS}, ensure_ascii=False, indent=2), encoding="utf-8")
    log("ALL PASS" if ok else "SOME CHECKS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
