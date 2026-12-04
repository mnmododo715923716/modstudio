#!/usr/bin/env python3
"""Project tabs stay reachable while the conversation is scrolled (headless Chrome/Edge, phone and desktop).

Opens a project's chat, pads the message list so the page is long, scrolls to the bottom and checks that
the tab bar sits right under the top bar, is not covered by the task status card, and switches tabs.
  python tests/e2e/sticky_tabs_check.py --base http://127.0.0.1:8765 --user load01 --password ... --out DIR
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

sys.path.insert(0, str(Path(__file__).parent))
from ui_check import ANDROID_UA, BROWSERS, Page  # noqa: E402

VIEWPORTS = [("phone", 390, 844, True), ("desktop", 1280, 800, False)]


async def run(a) -> int:
    browser = next(p for p in BROWSERS if Path(p).exists())
    prof = tempfile.mkdtemp(prefix="msui-")
    proc = subprocess.Popen([browser, "--headless=new", "--remote-debugging-port=9334", f"--user-data-dir={prof}", "--no-first-run",
                             "--disable-gpu", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    report, ok_all = {}, True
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
            for d in ("Runtime", "Log", "Page"):
                await pg.cmd(f"{d}.enable")
            await pg.cmd("Page.navigate", url=a.base + "/#/login")
            await pg.wait_for("document.querySelector('form input')")
            await pg.js(f"""(() => {{ const i = document.querySelectorAll('form input'); i[0].value = {json.dumps(a.user)}; i[1].value = {json.dumps(a.password)};
                          document.querySelector('form').requestSubmit(); return true; }})()""")
            await pg.wait_for("location.hash === '#/projects'")
            await pg.wait_for("document.querySelector('.card a.cover')")
            pid = await pg.js("document.querySelector('.card a.cover').getAttribute('href').split('/')[2]")
            for name, w, hgt, mobile in VIEWPORTS:
                await pg.cmd("Emulation.setDeviceMetricsOverride", width=w, height=hgt, deviceScaleFactor=2 if mobile else 1, mobile=mobile)
                if mobile:
                    await pg.cmd("Emulation.setUserAgentOverride", userAgent=ANDROID_UA)
                await pg.js(f"location.hash = '#/p/{pid}/info'")
                await pg.wait_for("document.querySelector('.kv')")
                await pg.js(f"location.hash = '#/p/{pid}/chat'")
                await pg.wait_for("document.querySelector('.msgs') && document.querySelector('.composer')")
                await asyncio.sleep(0.5)
                # A long conversation (test-only padding, not saved anywhere).
                await pg.js("""(() => { const box = document.querySelector('.msgs');
                    for (let i = 0; i < 60; i++) { const m = document.createElement('div'); m.className = 'msg assistant';
                      m.textContent = '（测试填充）第 ' + (i + 1) + ' 条较长的对话内容，用来把页面撑长。'.repeat(3); box.append(m); }
                    window.scrollTo({ top: document.body.scrollHeight }); return true; })()""")
                await asyncio.sleep(0.6)
                m = await pg.js("""(() => { const r = s => { const e = document.querySelector(s); return e ? e.getBoundingClientRect() : null; };
                    const bar = r('.topbar'), tabs = r('.tabs'), card = r('.status-card');
                    const btn = [...document.querySelectorAll('.tabs button')].find(b => b.textContent === '构建与下载');
                    const br = btn.getBoundingClientRect(); const hit = document.elementFromPoint(br.left + br.width / 2, br.top + br.height / 2);
                    return { scrollY: Math.round(window.scrollY), topbar_bottom: Math.round(bar.bottom), tabs_top: Math.round(tabs.top),
                             tabs_bottom: Math.round(tabs.bottom), status_card_top: card ? Math.round(card.top) : null,
                             tab_button_clickable: hit === btn || btn.contains(hit),
                             no_horizontal_scroll: document.documentElement.scrollWidth <= window.innerWidth }; })()""")
                png = await pg.cmd("Page.captureScreenshot", format="png")
                (out / f"{name}-chat-scrolled.png").write_bytes(base64.b64decode(png["data"]))
                await pg.js("[...document.querySelectorAll('.tabs button')].find(b => b.textContent === '构建与下载').click()")
                switched = await pg.wait_for(f"location.hash === '#/p/{pid}/builds'", 10)
                await asyncio.sleep(0.6)
                m["switched_to_builds"] = switched
                m["builds_scroll_y"] = await pg.js("Math.round(window.scrollY)")
                png = await pg.cmd("Page.captureScreenshot", format="png")
                (out / f"{name}-after-switch.png").write_bytes(base64.b64decode(png["data"]))
                m["checks"] = {
                    "page_scrolled": m["scrollY"] > 500,
                    "tabs_pinned_under_topbar": abs(m["tabs_top"] - m["topbar_bottom"]) <= 1,
                    "status_card_below_tabs": m["status_card_top"] is None or m["status_card_top"] >= m["tabs_bottom"],
                    "tab_button_clickable": m["tab_button_clickable"],
                    "switched_and_at_top": switched and m["builds_scroll_y"] == 0,
                    "no_horizontal_scroll": m["no_horizontal_scroll"],
                }
                ok_all &= all(m["checks"].values())
                report[name] = m
            report["errors"] = pg.errors
            ok_all &= not pg.errors
            pump.cancel()
    finally:
        proc.terminate()
    report["ok"] = ok_all
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if ok_all else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--out", required=True)
    sys.exit(asyncio.run(run(ap.parse_args())))
