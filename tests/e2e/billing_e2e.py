#!/usr/bin/env python3
"""End-to-end check of billing with the real web, supervisor, task container and Claude Code CLI; the model is
tests/fake_anthropic.py, which reports 100 input / 20 output tokens per API call.
  python tests/e2e/billing_e2e.py --env-file ITEST.env --admin-password-file admin.pw --out DIR
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_e2e import Client, Supervisor, create, events, log, wait_task  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", required=True)
    ap.add_argument("--admin-password-file", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    env = dict(line.split("=", 1) for line in Path(a.env_file).read_text(encoding="utf-8").splitlines() if "=" in line and not line.startswith("#"))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    sup = Supervisor(a.env_file, str(out / "supervisor.log"))
    sup.start()
    checks = {}
    try:
        cl = Client(f"http://127.0.0.1:{env.get('MODSTUDIO_PORT', '8000')}", "admin", Path(a.admin_password_file).read_text(encoding="utf-8").strip())
        before = cl.get("/api/usage")["total"]["cost_usd"]
        p, _ = create(cl, "Billing Mod", f"bill{int(time.time()) % 1000000}", "forge-1.20.1", "[[FAKE:DECIDE]] 做一台矿石加工机")
        wait_task(cl, p["task_id"], timeout=900)
        ends = [e["data"] for e in events(cl, p["task_id"]) if e["type"] == "agent_end"]
        usage = cl.get(f"/api/projects/{p['project_id']}/usage")
        tot = usage["total"]
        expect = round(tot["input_tokens"] * 4.8 / 1e6 + tot["output_tokens"] * 24 / 1e6, 6)
        checks["agent_end carries the run's usage"] = bool(ends) and all(isinstance(d.get("usage"), dict) for d in ends)
        checks["tokens recorded from the real CLI"] = tot["runs"] == len(ends) and tot["input_tokens"] > 0 and tot["output_tokens"] > 0
        checks["cost = in*4.8/1M + out*24/1M"] = abs(tot["cost_usd"] - expect) < 1e-9 and tot["cost_usd"] > 0
        final = [m["content"] for m in cl.get(f"/api/projects/{p['project_id']}/messages") if m["role"] == "platform"][-1]
        checks["task's final message shows its cost"] = "本轮费用" in final
        after = cl.get("/api/usage")["total"]["cost_usd"]
        checks["user total grew by the project's cost"] = abs(after - before - tot["cost_usd"]) < 1e-6
        checks["admin total includes it"] = cl.get("/api/admin/usage")["total"]["cost_usd"] >= after - 1e-9
        report = {"usage": usage, "agent_end_usage": [d.get("usage") for d in ends], "final_message": final, "checks": checks}
        (out / "billing-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        for k, v in checks.items():
            log("PASS" if v else "FAIL", k)
        log("project", p["project_id"], json.dumps(tot))
    finally:
        sup.stop()
    ok = all(checks.values()) and bool(checks)
    log("ALL PASS" if ok else "SOME CHECKS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
