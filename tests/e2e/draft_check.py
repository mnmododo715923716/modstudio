#!/usr/bin/env python3
"""One-sentence requirement draft on the "新建" page: generate, the form is filled for review, nothing is created.

  python tests/e2e/draft_check.py --base http://127.0.0.1:8765 --user player --password ... --out DIR
Use a test instance whose model is tests/fake_anthropic.py (each run records one small usage row).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
from pathlib import Path

import websockets

sys.path.insert(0, str(Path(__file__).parent))
from ui_check import ANDROID_UA, Page, start_browser  # noqa: E402

FORM = """(() => { const f = document.querySelector('form'); const i = f.querySelectorAll('input');
  return { name: i[0].value, mod_id: i[1].value, desc: [...i].find(x => x.placeholder.startsWith('一句话简介')).value,
           reqs: f.querySelector('textarea:not(.draft-idea)').value, note: document.querySelector('.draft-result').innerText,
           no_horizontal_scroll: document.documentElement.scrollWidth <= window.innerWidth }; })()"""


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
            report["projects_before"] = await pg.js("fetch('/api/projects').then(r => r.json()).then(d => (d.projects || d).length)")
            for name, w, hgt, mobile in (("phone", 390, 844, True), ("desktop", 1280, 900, False)):
                await pg.cmd("Emulation.setDeviceMetricsOverride", width=w, height=hgt, deviceScaleFactor=2 if mobile else 1, mobile=mobile)
                if mobile:
                    await pg.cmd("Emulation.setUserAgentOverride", userAgent=ANDROID_UA)
                await pg.js("location.hash = '#/projects'")
                await asyncio.sleep(0.3)
                await pg.js("location.hash = '#/new'")
                await pg.wait_for("document.querySelector('.draft-box .draft-btn')")
                await pg.js("""(() => { const i = document.querySelector('.draft-idea'); i.value = '做一台把矿石加工成两倍粉末的机器';
                               document.querySelector('.draft-btn').click(); return true; })()""")
                await pg.wait_for("document.querySelector('.draft-result').innerText.includes('草稿已填入')", 30)
                await asyncio.sleep(0.3)
                report[name] = await pg.js(FORM)
                png = await pg.cmd("Page.captureScreenshot", format="png", captureBeyondViewport=True)
                (out / f"{name}-new.png").write_bytes(base64.b64decode(png["data"]))
            # The user edits the draft; a second generation asks before overwriting (declined here).
            await pg.js("window.confirm = () => false; document.querySelector('form textarea:not(.draft-idea)').value += '\\n- 用户补充'; true")
            await pg.js("document.querySelector('.draft-btn').click(); true")
            await asyncio.sleep(1)
            report["edit_kept_when_declined"] = await pg.js("document.querySelector('form textarea:not(.draft-idea)').value.endsWith('用户补充')")
            report["projects_after"] = await pg.js("fetch('/api/projects').then(r => r.json()).then(d => (d.projects || d).length)")
            report["usage_drafts"] = await pg.js("fetch('/api/usage').then(r => r.json()).then(d => d.drafts)")
            await pg.js("location.hash = '#/projects'")
            report["projects_page_shows_drafts"] = bool(await pg.wait_for("document.body.innerText.includes('一句话生成需求')", 10))
            report["errors"] = pg.errors
            pump.cancel()
    finally:
        proc.terminate()
    ok = (all(report[n]["mod_id"] == "testore" and report[n]["name"] == "测试矿石加工机" and report[n]["reqs"].startswith("## 概述")
              and report[n]["desc"] and "是否需要升级插槽" in report[n]["note"] and report[n]["no_horizontal_scroll"] for n in ("phone", "desktop"))
          and report["edit_kept_when_declined"] and report["projects_after"] == report["projects_before"]
          and report["usage_drafts"]["runs"] >= 2 and report["projects_page_shows_drafts"] and not report["errors"])
    report["ok"] = ok
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    for k in ("--base", "--user", "--password", "--out"):
        ap.add_argument(k, required=True)
    sys.exit(asyncio.run(run(ap.parse_args())))
