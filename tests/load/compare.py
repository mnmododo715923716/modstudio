"""Side-by-side comparison of k6 summary exports (stress.js)."""
import json
import sys

runs = [(p.split("=", 1) if "=" in p else (p, p)) for p in sys.argv[1:]]
data = {label: json.load(open(path, encoding="utf-8"))["metrics"] for label, path in runs}


def val(m, metric, key):
    v = m.get(metric, {}).get("values", {})
    return v.get(key)


rows = [("browse 阶段 p50 (ms)", "http_req_duration{scenario:browse}", "med"),
        ("browse 阶段 p95 (ms)", "http_req_duration{scenario:browse}", "p(95)"),
        ("browse 阶段 失败率", "http_req_failed{scenario:browse}", "rate"),
        ("登录阶段 p50 (ms)", "http_req_duration{name:POST /api/auth/login}", "med"),
        ("登录阶段 失败率", "http_req_failed{scenario:login}", "rate"),
        ("混合阶段 浏览 p50 (ms)", "http_req_duration{scenario:mixed_browse}", "med"),
        ("混合阶段 浏览 p95 (ms)", "http_req_duration{scenario:mixed_browse}", "p(95)"),
        ("混合阶段 浏览 失败率", "http_req_failed{scenario:mixed_browse}", "rate"),
        ("混合阶段 事件写入 p50 (ms)", "http_req_duration{scenario:mixed_ingest}", "med"),
        ("混合阶段 事件写入 p95 (ms)", "http_req_duration{scenario:mixed_ingest}", "p(95)"),
        ("混合阶段 事件写入 失败率", "http_req_failed{scenario:mixed_ingest}", "rate"),
        ("写入的事件数", "events_ingested", "count"),
        ("总请求数", "http_reqs", "count"),
        ("平均吞吐 (req/s)", "http_reqs", "rate")]
labels = [l for l, _ in runs]
print("| 指标 | " + " | ".join(labels) + " |")
print("|---|" + "---|" * len(labels))
for title, metric, key in rows:
    cells = []
    for l in labels:
        v = val(data[l], metric, key)
        cells.append("—" if v is None else (f"{v * 100:.1f}%" if key == "rate" and "failed" in metric else f"{v:,.1f}" if isinstance(v, float) else f"{v:,}"))
    print(f"| {title} | " + " | ".join(cells) + " |")
