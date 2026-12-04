"use strict";
// Mod Studio front end: no framework, no innerHTML for dynamic data (XSS-safe by construction).

const S = { me: null, csrf: "", profiles: null, es: null, timers: [], routeToken: 0 };

// ---------------------------------------------------------------- helpers
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "text") el.textContent = v;
    else el.setAttribute(k, v === true ? "" : String(v));
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const $app = () => document.getElementById("app");
function toast(msg) { const t = document.getElementById("toast"); t.textContent = msg; t.classList.add("show"); clearTimeout(t._t); t._t = setTimeout(() => t.classList.remove("show"), 3500); }
function fmtTime(ts) { if (!ts) return "—"; const d = new Date(ts * 1000); return d.toLocaleString("zh-CN", { hour12: false }); }
function fmtDur(s) { if (s === null || s === undefined) return "—"; s = Math.round(s); const m = Math.floor(s / 60); return m ? `${m} 分 ${s % 60} 秒` : `${s} 秒`; }
function fmtSize(n) { if (!n && n !== 0) return "—"; return n > 1048576 ? (n / 1048576).toFixed(1) + " MB" : (n / 1024).toFixed(1) + " KB"; }
function reqId() { return (crypto.randomUUID ? crypto.randomUUID() : Date.now() + "-" + Math.random()).replace(/[^a-zA-Z0-9-]/g, ""); }
function clearTimers() { S.timers.forEach(clearInterval); S.timers = []; if (S.es) { S.es.close(); S.es = null; } }

async function api(path, opts = {}) {
  const o = { method: opts.method || "GET", headers: {}, credentials: "same-origin" };
  if (o.method !== "GET") o.headers["X-CSRF-Token"] = S.csrf;
  if (opts.json !== undefined) { o.headers["Content-Type"] = "application/json"; o.body = JSON.stringify(opts.json); }
  if (opts.form) o.body = opts.form;
  const r = await fetch(path, o);
  if (r.status === 401 && !path.startsWith("/api/auth/login")) { S.me = null; location.hash = "#/login"; throw new Error("请先登录"); }
  const ct = r.headers.get("content-type") || "";
  const data = ct.includes("application/json") ? await r.json() : await r.text();
  if (!r.ok) { const d = data && data.detail; throw new Error(typeof d === "string" ? d : Array.isArray(d) ? d.map(x => x.msg).join("；") : `请求失败 (${r.status})`); }
  return data;
}

// Minimal, safe rich text: ``` fences, `inline`, **bold**, paragraphs. Everything is text nodes.
function richText(text) {
  const wrap = h("div");
  const parts = String(text || "").split(/```[a-zA-Z0-9_-]*\n?/);
  parts.forEach((part, i) => {
    if (i % 2 === 1) { wrap.append(h("pre", {}, h("code", { text: part.replace(/\n$/, "") }))); return; }
    for (const para of part.split(/\n{2,}/)) {
      if (!para.trim()) continue;
      const p = h("p");
      para.split("\n").forEach((line, li) => {
        if (li) p.append(h("br"));
        line.split(/(`[^`]+`|\*\*[^*]+\*\*)/).forEach(seg => {
          if (/^`[^`]+`$/.test(seg)) p.append(h("code", { text: seg.slice(1, -1) }));
          else if (/^\*\*[^*]+\*\*$/.test(seg)) p.append(h("strong", { text: seg.slice(2, -2) }));
          else if (seg) p.append(document.createTextNode(seg));
        });
      });
      wrap.append(p);
    }
  });
  return wrap;
}

const STATE_CLASS = { succeeded: "good", built_untested: "warn", needs_decision: "info", failed: "bad", cancelled: "", timed_out: "bad", interrupted: "warn" };
const TERMINAL = ["succeeded", "built_untested", "needs_decision", "failed", "cancelled", "timed_out", "interrupted"];
const TEST_LABEL = { passed: ["通过", "good"], failed: ["失败", "bad"], error: ["出错", "bad"], blocked: ["受阻·未执行", "warn"], not_executed: ["未执行", "warn"],
  completed_unjudged: ["已执行·无法判定", "warn"], pending: ["待测试", ""] };
const BUILD_LABEL = { verified: ["已验证（测试通过）", "good"], candidate: ["候选·未完成测试", "warn"], test_failed: ["测试失败", "bad"], rejected: ["已拒绝", "bad"] };
const PROFILE_CLASS = { verified_load: "good", verified_build: "info", experimental: "warn", unavailable: "" };
function dbLine(d) {
  if (!d) return null;
  if (d.location !== "volume") return h("div", { class: "muted" }, `数据库：数据文件夹 ${d.path}（启动时可用 scripts\\start.ps1 -Db volume 移到 Docker 卷）`);
  const last = d.last_backup ? `${new Date(d.last_backup.last_at * 1000).toLocaleString()}（${d.last_backup.reason}）` : "尚无";
  const p = d.pending ? `；此后已完成 ${d.pending.small} 次微调、${d.pending.big} 次大调` : "";
  return h("div", { class: "muted" }, `数据库：Docker 卷 ${d.path} · 最近备份 ${last}${p} · ${d.rule}，备份在 ${d.backups_dir}`);
}

function fmtUsd(v) { v = Number(v || 0); return "$" + (v >= 100 ? v.toFixed(2) : v.toFixed(4)); }
function fmtTok(n) { n = Number(n || 0); return n >= 1e6 ? (n / 1e6).toFixed(2) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "K" : String(n); }
function priceLine(pr) {
  return `单价（美元/百万 token）：输入 ${pr.input} · 输出 ${pr.output} · 缓存写入 ${pr.cache_write} · 缓存读取 ${pr.cache_read}`;
}
// Token totals of usage rows: cache writes/reads are input tokens too.
function usageCells(u) {
  return [h("td", {}, fmtTok(u.input_tokens + u.cache_creation_tokens + u.cache_read_tokens)), h("td", {}, fmtTok(u.output_tokens)), h("td", { class: "mono" }, fmtUsd(u.cost_usd))];
}
function badge(label, cls) { return h("span", { class: "badge " + (cls || "") , text: label }); }

// ---------------------------------------------------------------- routing
async function route() {
  clearTimers();
  // Only the newest navigation may render: a slower, older view finishing late must not
  // overwrite the page the user has already moved to.
  const token = ++S.routeToken;
  const show = (...nodes) => { if (token === S.routeToken) $app().replaceChildren(...nodes); };
  const hash = location.hash || "#/projects";
  if (!S.me && hash !== "#/login") {
    try { const me = await api("/api/auth/me"); S.me = me; S.csrf = me.csrf; } catch { return; }
  }
  if (token !== S.routeToken) return;
  renderNav();
  const m = hash.match(/^#\/p\/([0-9a-f]{32})(?:\/(\w+))?/);
  try {
    if (hash === "#/login") return viewLogin(show);
    if (hash === "#/new") return await viewNew(show);
    if (hash === "#/admin") return await viewAdmin(show);
    if (m) return await viewProject(show, m[1], m[2] || "chat");
    return await viewProjects(show);
  } catch (e) { show(h("div", { class: "panel" }, "出错：", e.message)); }
}
window.addEventListener("hashchange", route);
window.addEventListener("load", route);

function renderNav() {
  const nav = document.getElementById("nav");
  nav.replaceChildren();
  if (!S.me) return;
  nav.append(h("a", { href: "#/projects" }, "项目"), h("a", { href: "#/new" }, "新建"));
  if (S.me.is_admin) nav.append(h("a", { href: "#/admin" }, "管理"));
  nav.append(h("span", { class: "muted" }, S.me.username),
    h("button", { onclick: async () => { await api("/api/auth/logout", { method: "POST" }).catch(() => {}); S.me = null; location.hash = "#/login"; } }, "退出"));
}

// ---------------------------------------------------------------- login
function viewLogin(show) {
  const u = h("input", { autocomplete: "username", required: true });
  const p = h("input", { type: "password", autocomplete: "current-password", required: true });
  const btn = h("button", { class: "primary", type: "submit" }, "登录");
  const form = h("form", { class: "panel", onsubmit: async (e) => {
    e.preventDefault(); btn.disabled = true;
    try { const r = await api("/api/auth/login", { method: "POST", json: { username: u.value, password: p.value } }); S.csrf = r.csrf;
      S.me = await api("/api/auth/me"); location.hash = "#/projects"; }
    catch (err) { toast(err.message); } finally { btn.disabled = false; }
  } }, h("h1", {}, "登录 Mod Studio"), h("label", {}, "用户名"), u, h("label", {}, "密码"), p, h("div", { class: "mt" }, btn),
    h("p", { class: "muted" }, "账号由管理员创建。"));
  show(form);
}

// ---------------------------------------------------------------- projects list
async function viewProjects(show) {
  const list = await api("/api/projects");
  const usage = await api("/api/usage");
  const box = h("div", { class: "list" });
  if (!list.length) box.append(h("div", { class: "panel" }, "还没有项目。", h("a", { href: "#/new" }, "创建第一个模组项目")));
  for (const p of list) {
    box.append(h("div", { class: "card" }, h("a", { class: "cover", href: `#/p/${p.id}` },
      h("div", { class: "row" }, h("strong", { class: "grow" }, p.name), p.last_state ? badge(p.last_state, STATE_CLASS[p.last_state]) : null),
      h("div", { class: "muted" }, `${p.mod_id} · Minecraft ${p.minecraft} · ${p.loader} ${p.loader_version} · 更新于 ${fmtTime(p.updated_at)} · 费用 ${fmtUsd(p.cost_usd)}`))));
  }
  const total = h("div", { class: "panel row" }, h("span", { class: "grow" }, "总费用（含已删除项目）"), h("strong", { class: "mono" }, fmtUsd(usage.total.cost_usd)),
    h("span", { class: "muted" }, `用量记录 ${usage.total.runs} 条` + (usage.drafts && usage.drafts.runs ? `，其中一句话生成需求 ${usage.drafts.runs} 次 ${fmtUsd(usage.drafts.cost_usd)}` : "")));
  show(h("div", { class: "row" }, h("h1", { class: "grow" }, "我的项目"), h("a", { class: "btn primary", href: "#/new" }, "新建项目")), total, box);
}

// ---------------------------------------------------------------- new project
// Claude Code thinking effort (claude --effort), per project; default the highest.
const EFFORT_HINT = "越高越仔细、越慢、费用越高；“最高”适合复杂功能，简单修改可以调低。从下一次 Claude 运行开始生效。";
async function effortSelect(value) {
  const e = S.efforts || (S.efforts = await api("/api/efforts"));
  const sel = h("select", {}, e.levels.map(l => h("option", { value: l.id }, `${l.label}（${l.id}）`)));
  sel.value = value || e.default;
  return sel;
}

// The project's effort, editable wherever it is shown (chat composer, project info); saved on change.
async function effortControl(pid, project) {
  const sel = await effortSelect(project.effort);
  const note = h("span", { class: "muted" });
  sel.title = EFFORT_HINT;
  sel.addEventListener("change", async () => {
    sel.disabled = true;
    try {
      await api(`/api/projects/${pid}/settings`, { method: "POST", json: { effort: sel.value } });
      project.effort = sel.value;
      note.textContent = "已保存，从下一个任务开始生效";
    } catch (e) { toast(e.message); sel.value = project.effort; }
    finally { sel.disabled = false; }
  });
  return { sel, note };
}

async function viewNew(show) {
  const data = S.profiles || (S.profiles = await api("/api/profiles"));
  const effort = await effortSelect();
  const name = h("input", { maxlength: 80, required: true, placeholder: "例如：矿石加工机" });
  const modid = h("input", { maxlength: 64, required: true, placeholder: "orepro", pattern: "[a-z][a-z0-9_]{1,63}" });
  const pkg = h("input", { maxlength: 128, placeholder: "留空自动生成 com.modstudio.<modid>" });
  const ver = h("input", { value: "0.1.0", maxlength: 32 });
  const desc = h("input", { maxlength: 300, placeholder: "一句话简介（可选）" });
  const sel = h("select", { required: true });
  const groups = { verified_load: "已验证加载", verified_build: "已验证构建", experimental: "未验证/实验性", unavailable: "暂不可用" };
  for (const [st, label] of Object.entries(groups)) {
    const items = st === "unavailable" ? data.planned : data.profiles.filter(p => p.status === st);
    if (!items.length) continue;
    const g = h("optgroup", { label });
    for (const p of items) g.append(h("option", { value: p.id, disabled: !p.selectable }, `${p.display_name || p.id}${p.selectable ? "" : "（不可选）"}`));
    sel.append(g);
  }
  const firstOk = data.profiles.find(p => p.selectable); if (firstOk) sel.value = firstOk.id;
  const info = h("div", { class: "muted" });
  const showInfo = () => { const p = data.profiles.find(x => x.id === sel.value); info.replaceChildren(p ? h("span", {}, badge(p.status_label, PROFILE_CLASS[p.status]), " 游戏需要 Java ", String(p.game_java), "。", p.install_notes) : ""); };
  sel.addEventListener("change", showInfo); showInfo();
  const reqs = h("textarea", { required: true, maxlength: 20000, rows: 6, placeholder: "用自然语言描述：例如“增加一台自动加工矿石的机器，有进度条和能量条 GUI，矿石变成两倍粉末，并设计纹理”" });
  name.addEventListener("input", () => { if (!modid.dataset.touched) modid.value = name.value.toLowerCase().replace(/[^a-z0-9_]+/g, "_").replace(/^[^a-z]+/, "").slice(0, 40); });
  modid.addEventListener("input", () => { modid.dataset.touched = "1"; });
  // One sentence -> detailed requirements draft. It only fills the form below; the user reviews and edits it,
  // and nothing reaches Claude Code until "创建并开始开发".
  const idea = h("textarea", { class: "draft-idea", maxlength: 500, rows: 2, placeholder: "例如：做一台把矿石加工成两倍粉末的机器" });
  const draftNote = h("div", { class: "draft-result" });
  const moreOpts = h("details", {}, h("summary", {}, "更多选项"), h("label", {}, "Java 包名"), pkg, h("label", {}, "模组版本"), ver, h("label", {}, "简介"), desc);
  const draftBtn = h("button", { type: "button", class: "draft-btn" }, "生成详细需求");
  draftBtn.addEventListener("click", async () => {
    const text = idea.value.trim();
    if (text.length < 2) { toast("请先用一句话描述你想要的模组"); idea.focus(); return; }
    if (!sel.value) { toast("请先选择 Minecraft 版本"); return; }
    if (reqs.value.trim() && !confirm("下方已有需求内容，生成的草稿会替换它（名称、Mod ID、简介也会被替换）。继续吗？")) return;
    draftBtn.disabled = true; idea.disabled = true;
    draftBtn.textContent = "正在生成（约 30 秒到 2 分钟）…";
    draftNote.replaceChildren();
    try {
      const d = await api("/api/drafts/requirements", { method: "POST", json: { idea: text, profile_id: sel.value } });
      if (d.name) name.value = d.name;
      if (d.mod_id) { modid.value = d.mod_id; delete modid.dataset.touched; }
      else if (d.name && !modid.dataset.touched) name.dispatchEvent(new Event("input"));
      if (d.description) { desc.value = d.description; moreOpts.open = true; }
      reqs.value = d.requirements || "";
      reqs.rows = Math.min(24, Math.max(10, reqs.value.split("\n").length + 1));
      const list = (title, items) => items && items.length ? h("div", { class: "mt" }, h("strong", {}, title), h("ul", {}, items.map(x => h("li", {}, x)))) : null;
      draftNote.replaceChildren(h("div", { class: "draft-ok" },
        d.warning ? h("div", { class: "draft-warn" }, d.warning) : h("div", {}, "草稿已填入下方表单。请逐项审核、修改（特别是需求和 Mod ID），确认无误后再点“创建并开始开发”交给 Claude 开发。"),
        list("模型替你做的假设：", d.assumptions), list("建议你确认的问题（可直接在需求里补充答案）：", d.questions),
        d.cost_usd != null ? h("div", { class: "muted mt" }, `本次生成费用 ${fmtUsd(d.cost_usd)}`) : null));
      reqs.focus();
    } catch (err) { toast(err.message); draftNote.replaceChildren(h("div", { class: "draft-warn" }, "生成失败：" + err.message)); }
    finally { draftBtn.disabled = false; idea.disabled = false; draftBtn.textContent = "重新生成"; }
  });
  const draftBox = h("div", { class: "draft-box" }, h("label", {}, "一句话生成需求（可选）"), idea,
    h("div", { class: "row" }, draftBtn, h("span", { class: "muted" }, "按上面选定的版本扩写成详细需求，费用计入你的用量；生成后可修改")), draftNote);
  const btn = h("button", { class: "primary", type: "submit" }, "创建并开始开发");
  let rid = sessionStorage.getItem("newProjectRid") || reqId();
  sessionStorage.setItem("newProjectRid", rid);
  const form = h("form", { class: "panel", onsubmit: async (e) => {
    e.preventDefault(); btn.disabled = true;
    try {
      const r = await api("/api/projects", { method: "POST", json: { name: name.value, mod_id: modid.value, package: pkg.value || null,
        mod_version: ver.value, description: desc.value, profile_id: sel.value, requirements: reqs.value, client_request_id: rid,
        effort: effort.value } });
      sessionStorage.removeItem("newProjectRid");
      location.hash = `#/p/${r.project_id}`;
    } catch (err) { toast(err.message); btn.disabled = false; }
  } }, h("h1", {}, "新建模组项目"),
    h("label", {}, "Minecraft 版本与 Loader（创建后锁定，变更需迁移任务）"), sel, info,
    draftBox,
    h("label", {}, "模组名称"), name, h("label", {}, "Mod ID（创建后不可更改）"), modid,
    moreOpts,
    h("label", {}, "需求"), reqs,
    h("label", {}, "Claude 思考强度（之后可在“项目信息”里修改）"), effort, h("div", { class: "muted" }, EFFORT_HINT),
    h("div", { class: "mt" }, btn));
  show(form);
}

// ---------------------------------------------------------------- project view
// The top bar wraps on narrow screens, so sticky offsets are measured rather than fixed.
const stickyObs = typeof ResizeObserver === "function" ? new ResizeObserver(entries => {
  for (const e of entries) {
    const v = e.target.classList.contains("topbar") ? "--topbar-h" : "--tabs-h";
    document.documentElement.style.setProperty(v, `${e.target.getBoundingClientRect().height}px`);
  }
}) : null;
function trackSticky(tabs) {
  if (!stickyObs) return;
  stickyObs.disconnect();
  const bar = document.querySelector(".topbar");
  if (bar) stickyObs.observe(bar);
  if (tabs) stickyObs.observe(tabs);
}

async function viewProject(show, pid, tab) {
  const detail = await api(`/api/projects/${pid}`);
  const p = detail.project;
  const tabs = [["chat", "对话"], ["builds", "构建与下载"], ["assets", "素材预览"], ["tests", "游戏测试"], ["info", "项目信息"]];
  // Title, info and tabs are direct children of <main>: a sticky element only stays pinned inside its parent,
  // so wrapped in a short header div the tabs scrolled away with it.
  const tabBar = h("div", { class: "tabs" }, tabs.map(([k, label]) => h("button", { class: k === tab ? "active" : "", onclick: () => { location.hash = `#/p/${pid}/${k}`; } }, label)));
  const body = h("div");
  show(h("h1", {}, p.name),
    h("div", { class: "row muted" }, `${p.mod_id} · Minecraft ${p.minecraft} · ${p.loader} ${p.loader_version}`,
      detail.profile ? badge(detail.profile.status_label, PROFILE_CLASS[detail.profile.status]) : null),
    tabBar, body);
  trackSticky(tabBar);
  if (tab !== "chat") window.scrollTo({ top: 0 });  // the chat tab scrolls itself to the newest message
  if (tab === "chat") return tabChat(pid, detail, body);
  if (tab === "builds") return tabBuilds(pid, body);
  if (tab === "assets") return tabAssets(pid, body);
  if (tab === "tests") return tabTests(pid, body);
  return tabInfo(pid, detail, body);
}

const ROLE_LABEL = { user: "你", assistant: "AI", platform: "平台", build: "构建" };
function renderMsg(m, chat) {
  const meta = m.meta || {};
  const box = h("div", { class: `msg ${m.role}` }, h("div", { class: "who" }, `${ROLE_LABEL[m.role] || m.role} · ${fmtTime(m.created_at)}`));
  if (meta.decision && chat) box.append(decisionCard(meta.decision, chat));
  else if (m.role === "assistant") box.append(richText(m.content));
  else box.append(h("div", { class: "pre-wrap" }, m.content));
  if (meta.uploads && meta.uploads.length) box.append(h("div", { class: "muted" }, "附带日志：", meta.uploads.join("、")));
  return box;
}

// “需要你决定”: the agent stopped before building; a choice becomes the next task's requirement (same Claude session).
function decisionCard(d, chat) {
  const status = h("div", { class: "muted" });
  const other = h("textarea", { rows: 2, maxlength: 2000, placeholder: "都不合适？写下你的想法" });
  const controls = [];
  const card = h("div", { class: "decision" }, h("div", { class: "decision-title" }, "需要你决定"),
    h("div", { class: "decision-q" }, d.question));
  async function choose(choice, btn) {
    const prompt = `关于你上一轮提出的问题「${d.question}」，我的决定：${choice}`;
    if (!await chat.submit(prompt)) return;
    card.dataset.answered = "1";
    if (btn) btn.classList.add("chosen");
    status.textContent = `已选择：${choice}`;
    chat.refreshCards();
  }
  const opts = h("div", { class: "decision-options" });
  d.options.forEach((o, i) => {
    const b = h("button", { type: "button", class: "decision-option", onclick: () => choose(o.label + (o.description ? `（${o.description}）` : ""), b) },
      h("div", { class: "decision-label" }, o.label, i === d.recommended ? badge("推荐", "good") : null),
      o.description ? h("div", { class: "muted" }, o.description) : null);
    controls.push(b); opts.append(b);
  });
  const send = h("button", { type: "button", onclick: () => other.value.trim() ? choose(other.value.trim(), null) : toast("请先写下你的想法") }, "发送");
  controls.push(other, send);
  card.append(opts, h("details", {}, h("summary", {}, "其他想法"), other, h("div", { class: "row mt" }, send)), status);
  card.setControls = (enabled) => controls.forEach(c => { c.disabled = !enabled || card.dataset.answered === "1"; });
  card.markAnswered = () => { if (card.dataset.answered !== "1") { card.dataset.answered = "1"; status.textContent = status.textContent || "已回答（见下方你的回复）"; } };
  chat.cards.push(card);
  return card;
}

const EV_LABEL = { phase: "阶段", "agent.tool_use": "工具调用", "agent.tool_result": "工具结果", "agent.agent_init": "Claude 启动", build_result: "构建结果",
  build_candidate: "候选产物", game_test_result: "游戏测试", desktop_ready: "图形环境就绪", desktop_failed: "图形环境失败", session_resumed: "会话恢复",
  session_rebuilt: "会话重建", agent_end: "Claude 结束", agent_start: "Claude 开始", task_result: "任务结果", processes_reaped: "回收进程", decision_required: "需要你决定" };
function evLine(ev) {
  const d = ev.data || {};
  let summary = "";
  if (ev.type === "phase") summary = `${d.phase} ${d.detail || ""}`;
  else if (ev.type === "agent.tool_use") summary = `${d.name} ${d.input || ""}`;
  else if (ev.type === "agent.tool_result") summary = `${d.name || ""} ${d.is_error ? "错误" : "完成"} ${d.content || ""}`;
  else if (ev.type === "agent.agent_init") summary = `会话 ${d.session_id || ""} 权限模式 ${d.permission_mode} 模型 ${d.model || ""}`;
  else if (ev.type === "agent_end") summary = `${d.purpose} → ${d.outcome} ${d.detail || ""}（${fmtDur(d.duration_s)}）`;
  else if (ev.type === "build_result") summary = `第 ${d.attempt} 次 ${d.ok ? "通过" : "失败 " + (d.failure || "")}（${fmtDur(d.duration_s)}）`;
  else if (ev.type === "game_test_result") summary = `${d.status}：${d.reason || ""}`;
  else summary = JSON.stringify(d).slice(0, 300);
  return h("div", { class: "ev" }, h("b", {}, `#${ev.seq} ${EV_LABEL[ev.type] || ev.type} `), summary.slice(0, 600));
}

async function tabChat(pid, detail, body) {
  const msgsBox = h("div", { class: "msgs" });
  const statusBox = h("div", { class: "status-sticky" });  // sticky itself: its parent is the long chat body
  let lastMsgId = 0;
  let busy = !!detail.active_task;
  const chat = {
    cards: [],
    submit: async (prompt) => submitTask(prompt, "develop", []),
    refreshCards: () => chat.cards.forEach(c => c.setControls(!busy)),
  };
  async function loadMsgs() {
    const rows = await api(`/api/projects/${pid}/messages?after=${lastMsgId}`);
    for (const m of rows) {
      if (m.role === "user") chat.cards.forEach(c => c.markAnswered());  // a later reply answers earlier questions
      msgsBox.append(renderMsg(m, chat)); lastMsgId = Math.max(lastMsgId, m.id);
    }
    chat.refreshCards();
    if (rows.length) window.scrollTo({ top: document.body.scrollHeight });
  }
  await loadMsgs();
  if (!lastMsgId) msgsBox.append(h("div", { class: "muted" }, "暂无对话。"));

  // composer
  const uploads = await api(`/api/projects/${pid}/uploads`);
  const kind = h("select", {}, h("option", { value: "develop" }, "继续开发 / 修改"), h("option", { value: "repair" }, "根据日志修复"));
  const effort = await effortControl(pid, detail.project);
  effort.sel.classList.add("effort-select");
  const text = h("textarea", { rows: 3, maxlength: 20000, placeholder: "描述需要的修改，例如“把机器纹理改成橙色，加快加工速度”" });
  const checks = h("div", { class: "checks" });
  function renderChecks(list) {
    checks.replaceChildren(list.length ? h("div", { class: "muted" }, "选择本轮交给 AI 的日志：") : h("div", { class: "muted" }, "尚未上传日志。"));
    for (const u of list) checks.append(h("label", {}, h("input", { type: "checkbox", value: u.id }), `${u.display_name}（${fmtSize(u.size)}，${u.kind}）`));
  }
  renderChecks(uploads);
  const file = h("input", { type: "file", accept: ".log,.txt,text/plain" });
  const upBtn = h("button", { type: "button", onclick: async () => {
    if (!file.files[0]) return toast("请选择文件");
    const fd = new FormData(); fd.append("file", file.files[0]); upBtn.disabled = true;
    try { await api(`/api/projects/${pid}/uploads`, { method: "POST", form: fd }); renderChecks(await api(`/api/projects/${pid}/uploads`)); file.value = ""; toast("已上传"); }
    catch (e) { toast(e.message); } finally { upBtn.disabled = false; }
  } }, "上传日志");
  const send = h("button", { class: "primary", type: "submit" }, "提交给 AI");
  let rid = reqId();
  function setBusy(v) { busy = v; send.disabled = v; chat.refreshCards(); }
  async function submitTask(prompt, taskKind, ids) {
    if (busy) { toast("当前任务还在运行"); return false; }
    setBusy(true);
    try {
      const r = await api(`/api/projects/${pid}/tasks`, { method: "POST", json: { prompt, kind: taskKind, upload_ids: ids, client_request_id: rid } });
      rid = reqId(); await loadMsgs(); watchTask(r.task_id); return true;
    } catch (err) { toast(err.message); setBusy(false); return false; }
  }
  const composer = h("form", { class: "panel composer", onsubmit: async (e) => {
    e.preventDefault();
    const ids = [...checks.querySelectorAll("input:checked")].map(x => x.value);
    if (await submitTask(text.value, kind.value, ids)) text.value = "";
  } }, h("div", { class: "row" }, kind, h("span", { class: "row effort-group" }, h("span", { class: "muted" }, "思考强度"), effort.sel, effort.note)), text,
    h("details", {}, h("summary", {}, "上传 latest.log / debug.log / 崩溃报告"), h("div", { class: "row" }, file, upBtn), checks),
    h("div", { class: "row mt" }, h("span", { class: "grow muted" }, "关闭网页不会停止任务。"), send));

  body.replaceChildren(statusBox, msgsBox, composer);

  function watchTask(tid) {
    if (S.es) S.es.close();
    const log = h("div", { class: "techlog" });
    const st = h("div", { class: "row" });
    const cancel = h("button", { class: "danger", onclick: async () => { cancel.disabled = true; try { const r = await api(`/api/tasks/${tid}/cancel`, { method: "POST" }); toast(r.state === "cancelling" ? "正在取消…" : "已取消"); } catch (e) { toast(e.message); } } }, "取消任务");
    statusBox.replaceChildren(h("div", { class: "panel status-card" }, st, h("details", {}, h("summary", {}, "技术日志（工具调用、构建、MCP 事件）"), log)));
    setBusy(true);
    const es = new EventSource(`/api/tasks/${tid}/stream`);
    S.es = es;
    let lastPoll = 0;
    es.addEventListener("task_event", (e) => {
      const ev = JSON.parse(e.data); log.append(evLine(ev));
      if (["assistant_message", "decision_required", "build_result", "build_candidate", "game_test_result", "session_rebuilt", "agent_end"].includes(ev.type) && Date.now() - lastPoll > 500) { lastPoll = Date.now(); loadMsgs(); }
    });
    es.addEventListener("state", (e) => {
      const s = JSON.parse(e.data);
      const elapsed = s.started_at ? (s.finished_at || Date.now() / 1000) - s.started_at : null;
      st.replaceChildren(badge(s.state_label, STATE_CLASS[s.state]), h("span", { class: "grow muted" }, `${s.phase_detail || ""} · 已运行 ${fmtDur(elapsed)}${s.cancel_requested ? " · 取消中" : ""}`),
        TERMINAL.includes(s.state) ? null : cancel);
    });
    es.addEventListener("end", async () => { es.close(); S.es = null; setBusy(false); await loadMsgs(); });
  }
  if (detail.active_task) watchTask(detail.active_task.id);
  S.timers.push(setInterval(loadMsgs, 15000));
}

async function tabBuilds(pid, body) {
  const data = await api(`/api/projects/${pid}/builds`);
  const box = h("div", { class: "list" });
  if (!data.builds.length) box.append(h("div", { class: "panel" }, "还没有构建产物。"));
  const latestVerified = data.builds.find(b => b.id === data.latest_verified_build_id);
  box.append(h("div", { class: "panel" }, h("strong", {}, "最新已验证版本："), latestVerified ? `#${latestVerified.build_no} ${latestVerified.jar_name}` : "暂无（尚无通过 MCP 游戏测试的构建）"));
  for (const b of data.builds) {
    const [bl, bc] = BUILD_LABEL[b.status] || [b.status, ""];
    const [tl, tc] = TEST_LABEL[b.test_status] || [b.test_status, ""];
    const deps = (b.install.dependencies || []).map(d => `${d.id} ${d.version || d.range || ""}`).join("、");
    box.append(h("div", { class: "card" },
      h("div", { class: "row" }, h("strong", { class: "grow" }, `#${b.build_no} ${b.jar_name}`), badge(bl, bc), badge("游戏测试：" + tl, tc)),
      h("dl", { class: "kv" },
        h("dt", {}, "目标"), h("dd", {}, `Minecraft ${b.minecraft} · ${b.loader} ${b.loader_version} · 游戏 Java ${b.install.game_java}（构建 JDK ${b.jdk}）`),
        h("dt", {}, "版本"), h("dd", {}, b.mod_version || "—"),
        h("dt", {}, "SHA-256"), h("dd", { class: "mono" }, b.sha256),
        h("dt", {}, "大小"), h("dd", {}, fmtSize(b.size)),
        h("dt", {}, "源码提交"), h("dd", { class: "mono" }, b.commit_sha),
        h("dt", {}, "时间"), h("dd", {}, fmtTime(b.created_at)),
        h("dt", {}, "安装"), h("dd", {}, b.install.notes, deps ? ` 需要前置：${deps}` : ""),
        h("dt", {}, "校验"), h("dd", {}, b.checks.errors.length ? `错误：${b.checks.errors.join("；")}` : `结构/元数据/资源校验通过（${b.checks.stats.classes || 0} 个类，${b.checks.stats.assets || 0} 个资源）`)),
      h("div", { class: "row mt" },
        b.downloadable ? h("a", { class: "btn primary", href: `/api/builds/${b.id}/download` }, "下载 JAR") : h("span", { class: "muted" }, "不可下载"),
        h("a", { class: "btn", href: `/api/builds/${b.id}/log`, target: "_blank", rel: "noopener" }, "构建日志"),
        b.status !== "verified" ? h("span", { class: "muted" }, "该版本未通过游戏测试验证，请谨慎使用。") : null)));
  }
  body.replaceChildren(box);
}

async function tabAssets(pid, body) {
  const list = await api(`/api/projects/${pid}/assets`);
  if (!list.length) return body.replaceChildren(h("div", { class: "panel" }, "项目中还没有纹理。"));
  const cats = [...new Set(list.map(a => a.category))];
  const filter = h("select", {}, h("option", { value: "" }, "全部"), cats.map(c => h("option", { value: c }, c)));
  const grid = h("div", { class: "assets" });
  function render() {
    grid.replaceChildren();
    for (const a of list.filter(x => !filter.value || x.category === filter.value)) {
      const src = `/api/projects/${pid}/assets/file?path=${encodeURIComponent(a.path)}&t=${Math.round(a.mtime)}`;
      const img = h("img", { src, alt: a.name, loading: "lazy" });
      grid.append(h("div", { class: "asset" + (a.category === "gui" ? " gui" : "") + (a.animated ? " anim" : ""), onclick: () => {
        const z = h("div", { class: "zoom", onclick: () => z.remove() }, h("img", { src, alt: a.name })); document.body.append(z);
      } }, h("div", { class: "pix" }, img), h("div", {}, a.name), h("div", { class: "muted" }, `${a.width}×${a.height}${a.animated ? " 动画" : ""}${a.alpha ? " RGBA" : ""}`)));
    }
  }
  filter.addEventListener("change", render); render();
  body.replaceChildren(h("div", { class: "row mb" }, h("span", { class: "muted grow" }, `共 ${list.length} 张纹理（点击放大）。需要调整颜色或样式，请在对话中描述。`), filter), grid);
}

async function tabTests(pid, body) {
  const tasks = await api(`/api/projects/${pid}/tasks`);
  const box = h("div", { class: "list" });
  let any = false;
  for (const t of tasks.slice(0, 20)) {
    const d = await api(`/api/tasks/${t.id}`);
    for (const r of d.tests) {
      any = true;
      const [tl, tc] = TEST_LABEL[r.status] || [r.status, ""];
      const calls = (r.data.calls || []);
      box.append(h("div", { class: "card" },
        h("div", { class: "row" }, h("strong", { class: "grow" }, `任务 ${t.id.slice(0, 8)} · 第 ${r.attempt} 次构建`), badge(tl, tc)),
        h("div", {}, r.reason),
        h("div", { class: "muted" }, `MCP：${(r.data.mcp || {}).package || ""}@${(r.data.mcp || {}).version || ""} · 源码 ${(r.data.commit || "").slice(0, 10)} · JAR ${(r.data.jar_sha256 || "").slice(0, 12)}`),
        calls.length ? h("details", {}, h("summary", {}, `MCP 工具调用 ${calls.length} 次（原始返回）`),
          calls.map(c => h("div", {}, h("strong", {}, c.tool), c.is_error ? badge("错误", "bad") : null, h("pre", {}, c.text || "")))) : null,
        r.evidence.length ? h("div", { class: "row" }, r.evidence.map(f => /\.(png|jpg|webp)$/.test(f)
          ? h("a", { href: `/api/tests/${r.id}/files/${encodeURIComponent(f)}`, target: "_blank", rel: "noopener" }, h("img", { src: `/api/tests/${r.id}/files/${encodeURIComponent(f)}`, alt: f, class: "thumb" }))
          : h("a", { class: "btn", href: `/api/tests/${r.id}/files/${encodeURIComponent(f)}`, target: "_blank", rel: "noopener" }, f))) : null));
    }
  }
  if (!any) box.append(h("div", { class: "panel" }, "还没有游戏测试记录。"));
  body.replaceChildren(h("p", { class: "muted" }, "游戏测试由预装的 minecraft-dev MCP 执行；这里只展示 MCP 实际返回的结果与文件。"), box);
}

async function tabInfo(pid, detail, body) {
  const p = detail.project, pr = detail.profile || {};
  const tasks = await api(`/api/projects/${pid}/tasks`);
  const usage = await api(`/api/projects/${pid}/usage`);
  const ut = usage.total;
  const ORIGIN = { new: "新会话", resumed: "恢复会话", rebuilt_from_summary: "从项目摘要重建" };
  const effort = await effortControl(pid, p);
  body.replaceChildren(
    h("div", { class: "panel" }, h("dl", { class: "kv" },
      h("dt", {}, "Mod ID"), h("dd", { class: "mono" }, p.mod_id), h("dt", {}, "包名"), h("dd", { class: "mono" }, p.package),
      h("dt", {}, "版本组合"), h("dd", {}, `${pr.display_name || p.profile_id}（${pr.status_label || ""}，已锁定）`),
      h("dt", {}, "游戏 Java"), h("dd", {}, String(pr.game_java || "")), h("dt", {}, "创建时间"), h("dd", {}, fmtTime(p.created_at)),
      h("dt", {}, "Claude 思考强度"), h("dd", {}, h("div", { class: "row" }, effort.sel, effort.note), h("div", { class: "muted" }, EFFORT_HINT))),
      h("div", { class: "row mt" }, h("a", { class: "btn", href: `/api/projects/${pid}/export` }, "导出源码 ZIP"),
        h("a", { class: "btn", href: `/api/projects/${pid}/export?history=1` }, "导出源码（含 Git 历史）"))),
    h("h2", {}, "费用"),
    h("div", { class: "panel" },
      h("div", { class: "row" }, h("span", { class: "grow" }, "本项目总费用"), h("strong", { class: "mono" }, fmtUsd(ut.cost_usd))),
      h("div", { class: "muted" }, `用量记录 ${ut.runs} 条（每次 Claude 运行一条，历史补录按任务一条）· 输入 ${fmtTok(ut.input_tokens)}（另有缓存写入 ${fmtTok(ut.cache_creation_tokens)}、缓存读取 ${fmtTok(ut.cache_read_tokens)}）· 输出 ${fmtTok(ut.output_tokens)}`),
      h("div", { class: "muted" }, priceLine(usage.prices), "；每条记录按当时的单价计算。"),
      usage.tasks.length ? h("table", { class: "mt usage" }, h("tr", {}, h("th", {}, "任务"), h("th", {}, "输入"), h("th", {}, "输出"), h("th", {}, "费用")),
        usage.tasks.map(t => h("tr", {}, h("td", {}, `${fmtTime(t.created_at)} ${t.prompt.slice(0, 30)}`), ...usageCells(t)))) : h("div", { class: "muted mt" }, "暂无用量记录。")),
    h("h2", {}, "Claude 会话"),
    h("div", { class: "panel" }, detail.sessions.length ? h("table", {}, h("tr", {}, h("th", {}, "会话"), h("th", {}, "来源"), h("th", {}, "持久化"), h("th", {}, "时间")),
      detail.sessions.map(s => h("tr", {}, h("td", { class: "mono" }, s.session_id.slice(0, 13)), h("td", {}, ORIGIN[s.origin] || s.origin, s.parent_session_id ? `（承接 ${s.parent_session_id.slice(0, 8)}）` : ""),
        h("td", {}, s.transcript_persisted ? "是" : "否"), h("td", {}, fmtTime(s.created_at))))) : "尚无会话。"),
    h("h2", {}, "任务与源码版本"),
    h("div", { class: "list" }, tasks.map(t => h("div", { class: "card" },
      h("div", { class: "row" }, h("strong", { class: "grow" }, `${t.kind} · ${fmtTime(t.created_at)}`), badge(t.state, STATE_CLASS[t.state])),
      h("div", { class: "muted" }, t.prompt),
      h("div", { class: "mono" }, `源码：${(t.source.pre_task_commit || "—").slice(0, 10)} → ${(t.source.final_commit || "—").slice(0, 10)}  ${t.exit_reason || ""}`)))));
}

// ---------------------------------------------------------------- admin
async function viewAdmin(show) {
  const box = h("div");
  show(h("h1", {}, "管理"), box);
  const hl = await api("/api/admin/health");
  const sup = hl.scheduler.supervisors;
  const mcp = hl.dependencies.mcp;
  const prov = hl.dependencies.provider;
  const provOut = h("pre", {}, "（尚未执行；该检查会调用付费模型）");
  const provBtn = h("button", { onclick: async () => { provBtn.disabled = true; provOut.textContent = "检查中…";
    try { provOut.textContent = JSON.stringify(await api("/api/admin/provider-check", { method: "POST", json: { include_image: true } }), null, 2); }
    catch (e) { provOut.textContent = e.message; } finally { provBtn.disabled = false; } } }, "执行供应商兼容性检查");
  const nu = h("input", { placeholder: "用户名" }), np = h("input", { type: "password", placeholder: "初始密码（≥10 位）", autocomplete: "new-password" });
  const na = h("input", { type: "checkbox", class: "inline-check" });
  const users = await api("/api/admin/users");
  const tasks = await api("/api/admin/tasks");
  const usage = await api("/api/admin/usage");
  box.append(
    h("div", { class: "panel" }, h("h2", {}, "费用"),
      h("div", { class: "row" }, h("span", { class: "grow" }, "所有用户的总费用（含已删除项目）"), h("strong", { class: "mono" }, fmtUsd(usage.total.cost_usd))),
      h("div", { class: "muted" }, priceLine(usage.prices), "（在 .env 的 MODSTUDIO_PRICE_* 中修改）"),
      usage.projects.length ? h("table", { class: "mt usage" }, h("tr", {}, h("th", {}, "项目"), h("th", {}, "输入"), h("th", {}, "输出"), h("th", {}, "费用")),
        usage.projects.map(p => h("tr", {}, h("td", {}, `${p.username}/${p.name}${p.deleted ? "（已删除）" : ""}`), ...usageCells(p))),
        usage.drafts && usage.drafts.runs ? h("tr", {}, h("td", {}, `需求草稿（一句话生成，${usage.drafts.runs} 次）`), ...usageCells(usage.drafts)) : null) : h("div", { class: "muted mt" }, "暂无用量记录。")),
    h("div", { class: "panel" }, h("h2", {}, "Web"), h("div", {}, `数据目录 ${hl.web.data_dir} · 可用磁盘 ${hl.web.disk_free_gb} / ${hl.web.disk_total_gb} GB · 迁移 ${hl.web.db_migrations.join(",")}`),
      dbLine(hl.web.database)),
    h("div", { class: "panel" }, h("h2", {}, "调度器"), badge(hl.scheduler.online ? "在线" : "离线", hl.scheduler.online ? "good" : "bad"),
      sup.map(s => {
        const p = (s.info && s.info.progress) || {};
        const loop = s.progressing === null ? "" : s.progressing ? " · 调度循环正常" : ` · 调度循环停滞（${s.loop_age_s}s 未完成一轮）`;
        const dock = s.docker_ok === false ? " · Docker 无响应（暂停结束/删除任务）" : "";
        const paused = p.claims_paused_until && p.claims_paused_until * 1000 > Date.now() ? " · 容器启动失败，暂停领取新任务" : "";
        const bad = p.invalid_event_lines ? ` · 已跳过 ${p.invalid_event_lines} 行无效事件` : "";
        return h("div", { class: s.progressing === false || s.docker_ok === false ? "badge warn" : "muted" },
          `${s.id}：${s.online ? "在线" : "失联"}（${s.age_s}s 前）镜像 ${s.info.image || ""} Docker ${s.info.docker || "?"}${loop}${dock}${paused}${bad}`);
      }),
      h("div", {}, `任务统计：${JSON.stringify(hl.scheduler.task_counts)} · 并发上限 ${hl.scheduler.max_concurrency}`),
      hl.scheduler.stale_tasks.length ? h("div", { class: "badge warn" }, `${hl.scheduler.stale_tasks.length} 个运行中任务心跳超时`) : null),
    h("div", { class: "panel" }, h("h2", {}, "依赖配置"),
      h("div", {}, `模型供应商：${prov.base_url} · 鉴权 ${prov.auth_mode} · 凭据 ${prov.credential} · 模型 ${prov.model}`),
      prov.errors.map(e => h("div", { class: "badge bad" }, e)), prov.notes.map(e => h("div", { class: "muted" }, e)),
      h("div", {}, `Claude Code：${hl.dependencies.claude_code || "（调度器未上报）"}`),
      mcp ? mcp.map(m => h("div", {}, `MCP ${m.server}（${m.package}@${m.version}）：${m.tools.length} 个工具 · 连接 ${m.claude_mcp_list_connected ? "正常" : "未知"} · 游戏测试 ${m.game_test && m.game_test.available ? "由它提供" : "无"}`))
        : h("div", { class: "muted" }, "MCP 信息需调度器上报"),
      mcp ? h("div", {}, hl.dependencies.game_test_server ? `游戏测试 MCP：${hl.dependencies.game_test_server}` : h("span", { class: "badge warn" }, "没有提供游戏测试工具的 MCP")) : null,
      h("div", { class: "muted" }, `外部图像接口：${hl.dependencies.image_provider.enabled ? "已启用" : "未启用"}（${hl.dependencies.image_provider.note}）`),
      h("div", { class: "muted" }, "Profiles：", Object.entries(hl.dependencies.profiles).map(([k, v]) => `${k}=${v}`).join("，")),
      h("div", { class: "row mt" }, provBtn), provOut),
    h("div", { class: "panel" }, h("h2", {}, "用户"),
      h("table", {}, users.map(u => h("tr", {}, h("td", {}, u.username), h("td", {}, u.is_admin ? "管理员" : "用户"), h("td", {}, `项目 ${u.projects}`),
        h("td", {}, u.disabled ? "已停用" : ""), h("td", {}, h("button", { onclick: async () => { await api(`/api/admin/users/${u.id}`, { method: "POST", json: { disabled: !u.disabled } }).catch(e => toast(e.message)); route(); } }, u.disabled ? "启用" : "停用"))))),
      h("form", { onsubmit: async (e) => { e.preventDefault(); try { await api("/api/admin/users", { method: "POST", json: { username: nu.value, password: np.value, is_admin: na.checked } }); toast("已创建"); route(); } catch (err) { toast(err.message); } } },
        h("div", { class: "row" }, nu, np, h("label", { class: "row" }, na, "管理员"), h("button", { class: "primary", type: "submit" }, "创建用户")))),
    h("div", { class: "panel" }, h("h2", {}, "最近任务"), h("table", {}, tasks.slice(0, 50).map(t => h("tr", {},
      h("td", { class: "mono" }, t.id.slice(0, 8)), h("td", {}, `${t.username}/${t.project}`), h("td", {}, t.state), h("td", {}, t.container_name || ""),
      h("td", {}, [...TERMINAL, "queued"].includes(t.state) ? "" :
        h("button", { onclick: async () => { if (!confirm("确认对应容器已不存在？")) return; try { await api(`/api/admin/tasks/${t.id}/mark-interrupted`, { method: "POST" }); route(); } catch (e) { toast(e.message); } } }, "标记中断")))))));
}
