#!/usr/bin/env python3
"""Headless-browser UI check (Chrome/Edge DevTools Protocol) at an Android phone viewport.

Logs in through the real form, visits every view, records JS exceptions/console errors,
horizontal overflow and broken images, and saves screenshots.
  python tests/e2e/ui_check.py --base http://127.0.0.1:8765 --user player --password ... --out DIR [--admin-user admin --admin-password ...]
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

import websockets

BROWSERS = [r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            "/usr/bin/chromium", "/usr/bin/google-chrome"]
ANDROID_UA = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Mobile Safari/537.36"


def start_browser(timeout: float = 30.0):
    """Headless Chrome/Edge with remote debugging on a port the browser picks itself (port 0), read back from
    DevToolsActivePort. Fixed ports can fall inside a range Windows reserves for Hyper-V/WSL (9260-9359 on the
    verification machine), where the browser silently does not listen. Returns (process, page websocket url)."""
    browser = next(p for p in BROWSERS if Path(p).exists())
    prof = Path(tempfile.mkdtemp(prefix="msui-"))
    proc = subprocess.Popen([browser, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={prof}", "--no-first-run",
                             "--disable-gpu", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            port = int((prof / "DevToolsActivePort").read_text().split()[0])
            tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json"))
            pages = [t["webSocketDebuggerUrl"] for t in tabs if t["type"] == "page"]
            if pages:
                return proc, pages[0]
        except (OSError, ValueError, IndexError):
            pass
        time.sleep(0.3)
    proc.terminate()
    raise RuntimeError("headless browser did not expose DevTools in time")


class Page:
    def __init__(self, ws):
        self.ws, self.n, self.pending, self.errors = ws, 0, {}, []

    async def pump(self):
        async for raw in self.ws:
            msg = json.loads(raw)
            if "id" in msg and msg["id"] in self.pending:
                self.pending.pop(msg["id"]).set_result(msg)
            elif msg.get("method") == "Runtime.exceptionThrown":
                d = msg["params"]["exceptionDetails"]
                self.errors.append("exception: " + (d.get("exception", {}).get("description") or d.get("text", ""))[:300])
            elif msg.get("method") == "Runtime.consoleAPICalled" and msg["params"]["type"] == "error":
                self.errors.append("console.error: " + " ".join(str(a.get("value", a.get("description", ""))) for a in msg["params"]["args"])[:300])
            elif msg.get("method") == "Log.entryAdded" and msg["params"]["entry"]["level"] == "error":
                e = msg["params"]["entry"]
                if "favicon" not in e.get("url", ""):
                    self.errors.append(f"log: {e.get('text', '')[:200]} {e.get('url', '')}")

    async def cmd(self, method, **params):
        self.n += 1
        fut = asyncio.get_event_loop().create_future()
        self.pending[self.n] = fut
        await self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        res = await asyncio.wait_for(fut, 30)
        if "error" in res:
            raise RuntimeError(f"{method}: {res['error']}")
        return res.get("result", {})

    async def js(self, expr):
        r = await self.cmd("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        return r.get("result", {}).get("value")

    async def wait_for(self, expr, timeout=20):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if await self.js(f"!!({expr})"):
                return True
            await asyncio.sleep(0.3)
        return False


async def run(a):
    browser = next(p for p in BROWSERS if Path(p).exists())
    prof = tempfile.mkdtemp(prefix="msui-")
    proc = subprocess.Popen([browser, "--headless=new", "--remote-debugging-port=9333", f"--user-data-dir={prof}", "--no-first-run",
                             "--disable-gpu", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    report = {"browser": Path(browser).name, "viewport": "390x844 mobile (Android UA)", "views": {}}
    try:
        for _ in range(50):
            try:
                tabs = json.load(urllib.request.urlopen("http://127.0.0.1:9333/json"))
                break
            except OSError:
                time.sleep(0.2)
        ws_url = next(t["webSocketDebuggerUrl"] for t in tabs if t["type"] == "page")
        async with websockets.connect(ws_url, max_size=64 * 1024 * 1024) as ws:
            pg = Page(ws)
            pump = asyncio.create_task(pg.pump())
            await pg.cmd("Runtime.enable")
            await pg.cmd("Log.enable")
            await pg.cmd("Page.enable")
            await pg.cmd("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=2, mobile=True)
            await pg.cmd("Emulation.setUserAgentOverride", userAgent=ANDROID_UA)

            async def shot(name, wait_expr="true"):
                ok = await pg.wait_for(wait_expr)
                await asyncio.sleep(0.8)
                metrics = await pg.js("({sw: document.documentElement.scrollWidth, iw: window.innerWidth, "
                                      "broken: [...document.images].filter(i => i.complete && i.naturalWidth === 0).length, "
                                      "imgs: document.images.length, buttons: document.querySelectorAll('button,a.btn').length, "
                                      "text: document.getElementById('app').innerText.slice(0, 400)})")
                png = await pg.cmd("Page.captureScreenshot", format="png", captureBeyondViewport=False)
                (out / f"{name}.png").write_bytes(base64.b64decode(png["data"]))
                report["views"][name] = {"rendered": ok, "no_horizontal_scroll": metrics["sw"] <= metrics["iw"], **metrics, "errors_so_far": len(pg.errors)}

            async def goto(hash_):
                await pg.js(f"location.hash = {json.dumps(hash_)}")

            await pg.cmd("Page.navigate", url=a.base + "/#/login")
            await pg.wait_for("document.querySelector('form input')")
            await shot("01-login", "document.querySelector('form')")
            await pg.js(f"""(() => {{ const i = document.querySelectorAll('form input'); i[0].value = {json.dumps(a.user)}; i[1].value = {json.dumps(a.password)};
                          document.querySelector('form').requestSubmit(); return true; }})()""")
            await pg.wait_for("location.hash === '#/projects'")
            await shot("02-projects", "document.querySelector('.card') || document.querySelector('.panel')")
            pid = a.project or await pg.js("(document.querySelector('.card a.cover') || {getAttribute: () => ''}).getAttribute('href').split('/')[2] || ''")
            await goto("#/new")
            await shot("03-new-project", "document.querySelector('select optgroup')")
            report["views"]["03-new-project"]["profile_options"] = await pg.js(
                "[...document.querySelectorAll('select option')].map(o => o.textContent + (o.disabled ? ' [disabled]' : ''))")
            if pid:
                for tab, name, cond in (("chat", "04-chat", "document.querySelector('.msg')"), ("builds", "05-builds", "document.querySelector('.card') || document.querySelector('.panel')"),
                                        ("assets", "06-assets", "document.querySelector('.asset img')"), ("tests", "07-tests", "document.querySelector('.card') || document.querySelector('.panel')"),
                                        ("info", "08-info", "document.querySelector('.kv')")):
                    await goto(f"#/p/{pid}/{tab}")
                    await shot(name, cond)
                await goto(f"#/p/{pid}/chat")
                await pg.wait_for("document.querySelector('details summary')")
                report["views"]["04-chat"]["roles"] = await pg.js("[...document.querySelectorAll('.msg')].map(m => m.className.replace('msg ', ''))")
                report["views"]["04-chat"]["xss_probe_inert"] = await pg.js("!document.querySelector('.msg img[onerror], .msg script')")
            if a.admin_user:
                await pg.js("fetch('/api/auth/me').then(r => r.json()).then(m => fetch('/api/auth/logout', {method: 'POST', headers: {'X-CSRF-Token': m.csrf}}))")
                await pg.cmd("Network.clearBrowserCookies")
                await pg.cmd("Page.navigate", url=a.base + "/#/login")
                await pg.wait_for("document.querySelector('form input')")
                await pg.js(f"""(() => {{ const i = document.querySelectorAll('form input'); i[0].value = {json.dumps(a.admin_user)}; i[1].value = {json.dumps(a.admin_password)};
                              document.querySelector('form').requestSubmit(); return true; }})()""")
                await pg.wait_for("location.hash === '#/projects'")
                await goto("#/admin")
                await shot("09-admin", "document.querySelectorAll('.panel').length >= 4")
            pump.cancel()
            report["js_errors"] = pg.errors
    finally:
        proc.terminate()
    report["ok"] = (not report.get("js_errors") and all(v["rendered"] and v["no_horizontal_scroll"] and v["broken"] == 0 for v in report["views"].values()))
    (out / "ui-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "views"}, ensure_ascii=False))
    for k, v in report["views"].items():
        print(k, {x: v[x] for x in ("rendered", "no_horizontal_scroll", "broken", "imgs", "buttons")})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--admin-user")
    ap.add_argument("--admin-password")
    ap.add_argument("--out", required=True)
    ap.add_argument("--project", default="")
    asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    main()
