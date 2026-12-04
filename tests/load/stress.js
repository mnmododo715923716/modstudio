// Mod Studio web stress test (k6). Run ONLY against a test instance: it creates projects and posts fake task events.
//   k6 run -e BASE=http://127.0.0.1:8765 -e PASSWORD=... -e SUP_TOKEN=... -e USERS=50 tests/load/stress.js
// Accounts load01..loadNN must exist with PASSWORD (create-user --password-stdin). SUP_TOKEN is the instance's
// MODSTUDIO_SUPERVISOR_TOKEN (the ingest phase acts as a supervisor). Keep the instance's supervisor stopped so
// the projects' queued tasks never start containers.
import http from "k6/http";
import { check, sleep } from "k6";
import { Counter } from "k6/metrics";

const BASE = __ENV.BASE || "http://127.0.0.1:8765";
const USERS = parseInt(__ENV.USERS || "50", 10);
const PASSWORD = __ENV.PASSWORD;
const SUP = __ENV.SUP_TOKEN;
const eventsIngested = new Counter("events_ingested");

export const options = {
  discardResponseBodies: false,
  scenarios: {
    // Phase 1: browsing alone, ramping concurrency.
    browse: { executor: "ramping-vus", exec: "browse", startTime: "0s", startVUs: 0,
      stages: [{ duration: "30s", target: 50 }, { duration: "1m", target: 50 }, { duration: "30s", target: 150 },
               { duration: "1m", target: 150 }, { duration: "30s", target: 300 }, { duration: "1m", target: 300 }, { duration: "20s", target: 0 }] },
    // Phase 2: logins alone (scrypt N=2^15), ramping arrival rate.
    login: { executor: "ramping-arrival-rate", exec: "login", startTime: "5m10s", startRate: 1, timeUnit: "1s",
      preAllocatedVUs: 50, maxVUs: 300,
      stages: [{ duration: "30s", target: 5 }, { duration: "30s", target: 10 }, { duration: "30s", target: 20 },
               { duration: "30s", target: 40 }, { duration: "20s", target: 0 }] },
    // Phase 3: realistic mix: browsing + open live-task streams + running tasks posting events + some logins.
    mixed_browse: { executor: "constant-vus", exec: "browse", startTime: "8m10s", vus: 100, duration: "3m" },
    mixed_sse: { executor: "constant-vus", exec: "sse", startTime: "8m10s", vus: 200, duration: "3m" },
    mixed_ingest: { executor: "constant-arrival-rate", exec: "ingest", startTime: "8m10s", rate: 10, timeUnit: "1s",
      duration: "3m", preAllocatedVUs: 20, maxVUs: 100 },
    mixed_login: { executor: "constant-arrival-rate", exec: "login", startTime: "8m10s", rate: 2, timeUnit: "1s",
      duration: "3m", preAllocatedVUs: 10, maxVUs: 50 },
  },
  thresholds: {
    "http_req_failed{scenario:browse}": ["rate<0.01"],
    "http_req_duration{scenario:browse}": ["p(95)<500"],
    "http_req_failed{scenario:mixed_browse}": ["rate<0.01"],
    "http_req_duration{scenario:mixed_browse}": ["p(95)<500"],
    "http_req_failed{scenario:mixed_ingest}": ["rate<0.01"],
    "http_req_duration{scenario:mixed_ingest}": ["p(95)<1000"],
    "http_req_failed{scenario:login}": ["rate<0.05"],
  },
  summaryTrendStats: ["avg", "med", "p(90)", "p(95)", "p(99)", "max"],
};
// Per-endpoint latency in the summary (k6 only reports sub-metrics that have a threshold; these never fail).
for (const name of ["GET /", "GET /api/auth/me", "GET /api/projects", "GET /api/usage", "GET /api/projects/{pid}",
                    "GET /api/projects/{pid}/messages", "GET /api/projects/{pid}/uploads", "GET /api/projects/{pid}/tasks",
                    "GET /api/projects/{pid}/usage", "GET /api/tasks/{tid}", "POST /api/auth/login", "POST /internal/tasks/{tid}/events"]) {
  options.thresholds[`http_req_duration{name:${name}}`] = ["max>=0"];
}

function login1(i) {
  const name = `load${String(i).padStart(2, "0")}`;
  const r = http.post(`${BASE}/api/auth/login`, JSON.stringify({ username: name, password: PASSWORD }),
    { headers: { "Content-Type": "application/json" }, tags: { name: "POST /api/auth/login" } });
  if (r.status !== 200) return null;
  return { name, cookie: `ms_session=${r.cookies.ms_session[0].value}`, csrf: r.json("csrf") };
}

export function setup() {
  if (!PASSWORD || !SUP) throw new Error("set -e PASSWORD=... -e SUP_TOKEN=...");
  const users = [];
  for (let i = 1; i <= USERS; i++) {
    const u = login1(i);
    if (!u) throw new Error(`login failed for load${i}`);
    const h = { headers: { Cookie: u.cookie, "X-CSRF-Token": u.csrf, "Content-Type": "application/json" } };
    let projects = http.get(`${BASE}/api/projects`, h).json();
    if (!projects.length) {
      const body = { name: `压力测试 ${u.name}`, mod_id: `${u.name}mod`, profile_id: "forge-1.20.1", requirements: "压力测试项目",
                     client_request_id: `seed-${u.name}-0001` };
      const r = http.post(`${BASE}/api/projects`, JSON.stringify(body), h);
      if (r.status !== 200) throw new Error(`create project for ${u.name}: ${r.status} ${r.body}`);
      projects = http.get(`${BASE}/api/projects`, h).json();
    }
    u.pid = projects[0].id;
    u.tid = http.get(`${BASE}/api/projects/${u.pid}/tasks`, h).json()[0].id;
    users.push(u);
  }
  return { users };
}

function hdr(u, name) {
  return { headers: { Cookie: u.cookie, "X-CSRF-Token": u.csrf }, tags: { name } };
}

// One page view of the chat / project pages, as the front end loads them.
export function browse(data) {
  const u = data.users[(__VU - 1) % data.users.length];
  const reqs = [
    ["GET", `${BASE}/`, null, hdr(u, "GET /")],
    ["GET", `${BASE}/api/auth/me`, null, hdr(u, "GET /api/auth/me")],
    ["GET", `${BASE}/api/projects`, null, hdr(u, "GET /api/projects")],
    ["GET", `${BASE}/api/usage`, null, hdr(u, "GET /api/usage")],
    ["GET", `${BASE}/api/projects/${u.pid}`, null, hdr(u, "GET /api/projects/{pid}")],
    ["GET", `${BASE}/api/projects/${u.pid}/messages?after=0`, null, hdr(u, "GET /api/projects/{pid}/messages")],
    ["GET", `${BASE}/api/projects/${u.pid}/uploads`, null, hdr(u, "GET /api/projects/{pid}/uploads")],
    ["GET", `${BASE}/api/projects/${u.pid}/tasks`, null, hdr(u, "GET /api/projects/{pid}/tasks")],
    ["GET", `${BASE}/api/projects/${u.pid}/usage`, null, hdr(u, "GET /api/projects/{pid}/usage")],
    ["GET", `${BASE}/api/tasks/${u.tid}`, null, hdr(u, "GET /api/tasks/{tid}")],
  ];
  const res = http.batch(reqs);
  check(res, { "page view all 200": (rs) => rs.every((r) => r.status === 200) });
  sleep(1 + Math.random());
}

export function login() {
  const u = login1(1 + Math.floor(Math.random() * USERS));
  check(u, { "login ok": (x) => x !== null });
}

// The chat page keeps one live stream per running task; here the tasks stay queued, so streams stay open.
export function sse(data) {
  const u = data.users[(__VU - 1) % data.users.length];
  const r = http.get(`${BASE}/api/tasks/${u.tid}/stream`, { ...hdr(u, "GET /api/tasks/{tid}/stream"), timeout: "20s",
    responseCallback: http.expectedStatuses(200, 0) });
  check(r, { "stream opened (cut by client timeout)": (x) => x.status === 0 || x.status === 200 });
}

// A running task's supervisor delivering a batch of 10 events (assistant text, tool calls, usage).
export function ingest(data) {
  const u = data.users[(__VU * 7 + __ITER) % data.users.length];
  const base = 1000000 + __VU * 100000 + __ITER * 10;
  const evs = [{ seq: base, ts: Date.now() / 1000, type: "assistant_message", data: { text: "压力测试：已完成一步。", purpose: "develop" } }];
  for (let k = 1; k < 9; k++) evs.push({ seq: base + k, ts: Date.now() / 1000, type: "agent.tool_use", data: { name: "Bash", input: "ls" } });
  evs.push({ seq: base + 9, ts: Date.now() / 1000, type: "agent_end", data: { purpose: "develop", outcome: "ok",
    usage: { input_tokens: 1000, output_tokens: 200, cache_creation_input_tokens: 0, cache_read_input_tokens: 5000, source: "result" } } });
  const r = http.post(`${BASE}/internal/tasks/${u.tid}/events`, JSON.stringify({ events: evs }),
    { headers: { Authorization: `Bearer ${SUP}`, "Content-Type": "application/json" }, tags: { name: "POST /internal/tasks/{tid}/events" } });
  if (check(r, { "events accepted": (x) => x.status === 200 })) eventsIngested.add(evs.length);
}

export function handleSummary(data) {
  return { [__ENV.OUT || "stress-summary.json"]: JSON.stringify(data, null, 2), stdout: textSummary(data) };
}

function textSummary(data) {
  const lines = [];
  for (const [name, m] of Object.entries(data.metrics)) {
    if (!name.startsWith("http_req_duration{") && !name.startsWith("http_req_failed{") && !name.startsWith("checks") &&
        name !== "events_ingested" && name !== "http_reqs") continue;
    const v = m.values;
    lines.push(`${name}: ${Object.entries(v).map(([k, x]) => `${k}=${typeof x === "number" ? x.toFixed(2) : x}`).join(" ")}` +
      (m.thresholds ? `  thresholds: ${Object.entries(m.thresholds).map(([t, r]) => `${t} ${r.ok ? "ok" : "FAILED"}`).join(", ")}` : ""));
  }
  return lines.join("\n") + "\n";
}
