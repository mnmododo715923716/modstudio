#!/usr/bin/env python3
"""The thinking-effort selector in the chat composer: visible on phone and desktop, saves on change.

  python tests/e2e/effort_chat_check.py --base http://127.0.0.1:8765 --user player --password ... --out DIR
Uses a test instance: it changes the first project's effort to "high" and back.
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
from ui_check import ANDROID_UA, Page, start_browser  # noqa: E402


async def run(a) -> int:
    proc, ws_url = start_browser()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    report = {}
    try:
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
            for name, w, hgt, mobile in (("phone", 390, 844, True), ("desktop", 1280, 800, False)):
                await pg.cmd("Emulation.setDeviceMetricsOverride", width=w, height=hgt, deviceScaleFactor=2 if mobile else 1, mobile=mobile)
                if mobile:
                    await pg.cmd("Emulation.setUserAgentOverride", userAgent=ANDROID_UA)
                await pg.js(f"location.hash = '#/p/{pid}/info'")
                await pg.wait_for("document.querySelector('.kv')")
                await pg.js(f"location.hash = '#/p/{pid}/chat'")
                await pg.wait_for("document.querySelector('.composer .effort-select')")
                await asyncio.sleep(0.5)
                await pg.js("window.scrollTo({ top: document.body.scrollHeight }); true")
                await asyncio.sleep(0.4)
                png = await pg.cmd("Page.captureScreenshot", format="png")
                (out / f"{name}-composer.png").write_bytes(base64.b64decode(png["data"]))
                report[name] = await pg.js("""(() => { const s = document.querySelector('.composer .effort-select');
                    const r = s.getBoundingClientRect();
                    return { value: s.value, options: [...s.options].map(o => o.textContent), visible: r.width > 0 && r.height > 0,
                             inside_viewport: r.right <= window.innerWidth, no_horizontal_scroll: document.documentElement.scrollWidth <= window.innerWidth }; })()""")
            before = report["desktop"]["value"]
            await pg.js("""(() => { const s = document.querySelector('.composer .effort-select'); s.value = 'high';
                           s.dispatchEvent(new Event('change')); return true; })()""")
            report["saved_note"] = await pg.wait_for("document.querySelector('.composer').innerText.includes('已保存')", 10)
            report["api_after_change"] = await pg.js(f"fetch('/api/projects/{pid}').then(r => r.json()).then(d => d.project.effort)")
            await pg.js(f"location.hash = '#/p/{pid}/info'")
            await pg.wait_for("document.querySelector('.kv select')")
            report["info_tab_shows"] = await pg.js("document.querySelector('.kv select').value")
            await pg.js(f"""fetch('/api/auth/me').then(r => r.json()).then(m => fetch('/api/projects/{pid}/settings', {{method: 'POST',
                           headers: {{'Content-Type': 'application/json', 'X-CSRF-Token': m.csrf}}, body: JSON.stringify({{effort: {json.dumps(before)}}})}}))""")
            report["restored_to"] = before
            report["errors"] = pg.errors
            pump.cancel()
    finally:
        proc.terminate()
    ok = (all(report[n]["visible"] and report[n]["inside_viewport"] and report[n]["no_horizontal_scroll"] for n in ("phone", "desktop"))
          and report["saved_note"] and report["api_after_change"] == "high" and report["info_tab_shows"] == "high" and not report["errors"])
    report["ok"] = ok
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    for k in ("--base", "--user", "--password", "--out"):
        ap.add_argument(k, required=True)
    sys.exit(asyncio.run(run(ap.parse_args())))
