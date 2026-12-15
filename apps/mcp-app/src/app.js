import { App, applyDocumentTheme, applyHostStyleVariables } from "@modelcontextprotocol/ext-apps";

const STAGES = [
  { idx: 0, title: "规划定稿", role: "Win Claude / Mac Gemini", x: 92 },
  { idx: 1, title: "代码开发", role: "Linux Codex / 备路", x: 272 },
  { idx: 2, title: "检查 & CI", role: "Linux 5060", x: 452 },
  { idx: 3, title: "异构审查", role: "Codex / Claude", x: 632 },
  { idx: 4, title: "跨模型仲裁", role: "Gemini", x: 812 },
  { idx: 5, title: "合入同步", role: "main + README", x: 992 },
];
const ROLE_LABELS = { plan: "规划/统筹", develop: "代码开发", review: "独立审查", arbiter: "僵局仲裁" };
const STATE_LABELS = { running: "执行中", blocked: "待处理", review: "待验收", ready: "排队中", done: "已完成" };

let TOPO = null;
let ROADMAP = null;
let HUB_STATE = null;
let TAB = "overview";
let PERIOD = "today";
let PROJECT = "fleet-vla";
let TASK_FILTER = "relevant";

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTok = (n) => (!n ? "0" : n >= 1e6 ? (n / 1e6).toFixed(2) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "k" : String(n));
const fmtTime = (ts) => (ts ? new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" }) : "");

const app = new App({ name: "autoloop-monitor", version: "2.0.0" }, {});

function showErr(msg) { const el = $("err"); el.textContent = msg || ""; el.hidden = !msg; }

function applyResult(res) {
  const sc = res?.structuredContent;
  if (!sc) return;
  if (sc.error) { showErr("连接 13351 中台失败：" + sc.error); return; }
  showErr("");
  if (sc.initialTab && !TOPO) TAB = sc.initialTab;
  if (sc.initialProject && !TOPO) PROJECT = sc.initialProject;
  if (sc.topology) TOPO = sc.topology;
  if (sc.roadmap) ROADMAP = sc.roadmap;
  if (sc.state) HUB_STATE = sc.state;
  render();
}

async function refresh() {
  $("status").textContent = "同步中…";
  try {
    applyResult(await app.callServerTool({ name: "get_autoloop_all", arguments: {} }));
    $("status").textContent = "已同步 " + fmtTime(TOPO?.now);
  } catch (e) { $("status").textContent = "异常"; showErr(e.message || String(e)); }
}

async function callMutate(name, args) {
  $("status").textContent = "更新中…";
  try {
    applyResult(await app.callServerTool({ name, arguments: args }));
    $("status").textContent = "已更新 " + fmtTime(TOPO?.now || Date.now() / 1000);
  } catch (e) { showErr(e.message || String(e)); }
}

function render() {
  document.querySelectorAll("[data-tab]").forEach((b) => b.classList.toggle("on", b.dataset.tab === TAB));
  ["overview", "topology", "tasks"].forEach((t) => { $("view-" + t).hidden = (TAB !== t); });
  renderOverview();
  renderTopology();
  renderTasks();
}

function renderOverview() {
  const el = $("view-overview");
  const groups = ROADMAP?.groups || [];
  const allItems = groups.flatMap((g) => g.items || []);
  const doneCnt = allItems.filter((i) => i.done).length;
  const pct = allItems.length ? Math.round((doneCnt * 100) / allItems.length) : 0;

  const tasks = TOPO?.tasks || [];
  const running = tasks.filter((t) => t.state === "running").length;
  const ownerBlk = tasks.filter((t) => t.state === "blocked" && t.block_kind === "owner_decision").length;
  const review = tasks.filter((t) => t.state === "review").length;
  const liveCount = (TOPO?.live || []).length;

  const kpis = `
    <div class="kpis">
      <div class="kpi"><span class="k-lbl">总目标进度</span><b class="k-val">${pct}%</b><small>${doneCnt}/${allItems.length} 项</small></div>
      <div class="kpi"><span class="k-lbl">运行中</span><b class="k-val">${running + liveCount}</b><small>任务 ${running} · 规则 ${liveCount}</small></div>
      <div class="kpi ${ownerBlk ? "warn" : ""}"><span class="k-lbl">需你拍板</span><b class="k-val">${ownerBlk}</b><small>已过滤 AI 内部阻塞</small></div>
      <div class="kpi"><span class="k-lbl">待验收</span><b class="k-val">${review}</b><small>Draft / Review PR</small></div>
    </div>`;

  const routeBar = TOPO ? `<div class="card"><div class="chead"><b>当前四角色路由 & 模型</b><button class="btn" id="jump-topo">进入三机拓扑 →</button></div>
    <div class="pills">${Object.entries(ROLE_LABELS).map(([k, lbl]) => {
      const r = TOPO.routes?.[k] || {};
      const p = TOPO.role_profiles?.[k] || {};
      return `<span class="pill ${r.is_failover ? "fo" : ""}"><b>${lbl}</b> ${r.is_failover ? "⚡" : "●"} ${esc(r.selected || "-")} · <small>${esc(p.model || "")} (${esc(p.effort || "")})</small></span>`;
    }).join("")}</div></div>` : "";

  const rmHtml = ROADMAP ? `<div class="card">
    <div class="chead"><div><b>${esc(ROADMAP.title || "总目标路线图")}</b> <small class="muted">${esc(ROADMAP.subtitle || "")}</small></div><small class="muted">${esc(ROADMAP.updated_at || "")}</small></div>
    ${groups.map((g) => `
      <div class="rm-group">
        <div class="rm-gtitle">${esc(g.title)}</div>
        ${(g.items || []).map((it) => `
          <label class="rm-item ${it.done ? "done" : ""}">
            <input type="checkbox" data-rm-id="${esc(it.id)}" ${it.done ? "checked" : ""}/>
            <span>${esc(it.title)}</span>
            ${it.tag ? `<span class="rm-tag">${esc(it.tag)}</span>` : ""}
          </label>`).join("")}
      </div>`).join("")}
  </div>` : `<div class="card muted">路线图加载中…</div>`;

  el.innerHTML = kpis + routeBar + rmHtml;
  const jt = $("jump-topo");
  if (jt) jt.addEventListener("click", () => { TAB = "topology"; render(); });
  el.querySelectorAll("input[data-rm-id]").forEach((cb) => {
    cb.addEventListener("change", () => callMutate("mutate_roadmap", { action: "toggle", id: cb.dataset.rmId }));
  });
}

function renderTopology() {
  if (!TOPO) return;
  const proj = (TOPO.projects || []).find((p) => p.id === PROJECT) || (TOPO.projects || [])[0];
  if (proj) PROJECT = proj.id;

  const activeSlot = proj?.active_slot;
  const isFo = !!proj?.is_failover;
  $("machines").innerHTML = (TOPO.machines || []).map((m) => {
    const slots = (m.slots || []).map((s) => {
      const u = s.usage?.[PERIOD] || { rounds: 0, tokens: 0 };
      const act = s.id === activeSlot;
      const cls = ["slot", "st-" + s.status, act ? (isFo ? "act-fo" : "act") : ""].filter(Boolean).join(" ");
      const pct = s.quota_pct;
      const bar = pct != null ? `<div class="bar"><div class="fill ${pct >= 85 ? "hi" : ""}" style="width:${Math.min(100, pct)}%"></div></div>` : "";
      const btn = s.maintenance
        ? `<button class="btn warn" data-act="maint" data-slot="${esc(s.id)}" data-en="0">恢复</button>`
        : `<button class="btn" data-act="maint" data-slot="${esc(s.id)}" data-en="1">置灰</button>`;
      return `<div class="${cls}">
        <div class="slot-h"><span><i class="dot ${esc(s.status)}"></i><b>${esc(s.label)}</b> <small>${esc(s.account_label || "")}</small></span>${btn}</div>
        <div class="slot-m"><span>${esc(s.reason)}${act ? (isFo ? " · ⚡备路" : " · ▶主路") : ""}</span><span>${u.rounds} 轮 · ${fmtTok(u.tokens)} tok${pct != null ? ` · ${pct}%` : ""}</span></div>
        ${bar}
      </div>`;
    }).join("");
    return `<div class="mcard acc-${esc(m.accent || "blue")}"><div class="mhead"><b><i class="dot ${m.online ? "healthy" : "offline"}"></i> ${esc(m.label)}</b><span class="badge">${esc(m.role_badge)}</span></div><div class="slots">${slots}</div></div>`;
  }).join("");
  $("machines").querySelectorAll("button[data-act]").forEach((b) => {
    b.addEventListener("click", () => callMutate("mutate_topology", { action: "toggle_maintenance", slot_id: b.dataset.slot, enabled: b.dataset.en === "1" }));
  });

  $("ptabs").innerHTML = (TOPO.projects || []).map((p) =>
    `<button class="ptab ${p.id === PROJECT ? "on" : ""}" data-p="${esc(p.id)}">${esc(p.label)}</button>`
  ).join("");
  $("ptabs").querySelectorAll(".ptab").forEach((b) => b.addEventListener("click", () => { PROJECT = b.dataset.p; renderTopology(); }));

  renderSvg(proj);
  const t = proj?.active_task;
  $("taskbox").innerHTML = t
    ? `<span class="tag ${esc(t.state)}">${esc(STATE_LABELS[t.state] || t.state)}</span> <b>${esc(t.id)}</b> · ${esc(t.title)} <span class="muted">（${esc(proj.stage_label)} · ${esc(proj.active_slot || "-")}）</span>`
    : `<span class="muted">当前项目待命中</span>`;

  // Role route + Model + Effort controls
  const allSlots = (TOPO.machines || []).flatMap((m) => m.slots || []);
  const forced = TOPO.forced_routes || {};
  const profiles = TOPO.role_profiles || {};
  const models = TOPO.model_options || ["gpt-6.3-astra", "gpt-6.2-sol", "gemini-2.5-pro", "claude-opus-5-5"];
  const efforts = TOPO.effort_options || ["low", "medium", "high", "xhigh"];
  $("rctrls").innerHTML = Object.entries(ROLE_LABELS).map(([role, label]) => {
    const cur = forced[role] || "";
    const prof = profiles[role] || {};
    const sOpts = [`<option value="">自动 (${esc(TOPO.routes?.[role]?.selected || "-")})</option>`]
      .concat(allSlots.map((s) => `<option value="${esc(s.id)}" ${cur === s.id ? "selected" : ""}>锁定 → ${esc(s.id)}</option>`)).join("");
    const mOpts = models.map((m) => `<option value="${esc(m)}" ${prof.model === m ? "selected" : ""}>${esc(m)}</option>`).join("");
    const eOpts = efforts.map((e) => `<option value="${esc(e)}" ${prof.effort === e ? "selected" : ""}>强度: ${esc(e)}</option>`).join("");
    return `<div class="rctrl"><label>${label}</label><select data-role="${esc(role)}">${sOpts}</select>
      <div class="prow"><select data-pm="${esc(role)}">${mOpts}</select><select data-pe="${esc(role)}">${eOpts}</select></div></div>`;
  }).join("");
  $("rctrls").querySelectorAll("select[data-role]").forEach((s) => s.addEventListener("change", () => callMutate("mutate_topology", { action: "force_route", role: s.dataset.role, slot_id: s.value || null })));
  $("rctrls").querySelectorAll("select[data-pm]").forEach((s) => s.addEventListener("change", () => {
    const r = s.dataset.pm;
    const e = $("rctrls").querySelector(`select[data-pe="${r}"]`)?.value || "high";
    callMutate("mutate_topology", { action: "set_profile", role: r, model: s.value, effort: e });
  }));
  $("rctrls").querySelectorAll("select[data-pe]").forEach((s) => s.addEventListener("change", () => {
    const r = s.dataset.pe;
    const m = $("rctrls").querySelector(`select[data-pm="${r}"]`)?.value || "";
    callMutate("mutate_topology", { action: "set_profile", role: r, model: m, effort: s.value });
  }));
}

function renderSvg(proj) {
  const svg = $("flow");
  if (!proj) { svg.innerHTML = ""; return; }
  const cur = proj.stage_idx ?? 0;
  const isFo = !!proj.is_failover;
  const isBlk = proj.active_task?.state === "blocked";
  const slot = proj.active_slot || "linux:codex";
  const color = isBlk ? "#ef4444" : (isFo ? "#f97316" : "#3b82f6");
  const tops = [
    { id: "linux-5060", label: "Linux 5060 (Codex/Gemini/DSH)", x: 190, c: "#3b82f6" },
    { id: "mac-main", label: "Mac (Gemini主对话/备Codex)", x: 542, c: "#8b5cf6" },
    { id: "windows-main", label: "Windows (Claude大管家)", x: 894, c: "#10b981" },
  ];
  const mid = slot.startsWith("mac:") ? "mac-main" : (slot.startsWith("win:") ? "windows-main" : "linux-5060");
  const src = tops.find((n) => n.id === mid) || tops[0];
  const dst = STAGES[cur] || STAGES[0];
  const pathD = `M ${src.x} 54 C ${src.x} 116, ${dst.x} 116, ${dst.x} 174`;
  const badge = isFo ? `⚡切流 ${slot}` : `▶ ${slot} · ${proj.stage_label}`;
  const bw = Math.min(360, Math.max(150, badge.length * 8.5 + 22));
  const mx = (src.x + dst.x) / 2;

  const parts = [`<defs>
    <marker id="ad" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,1 L9,5 L0,9 z" fill="#10b981"/></marker>
    <marker id="ai" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,1 L9,5 L0,9 z" fill="#94a3b8"/></marker>
    <marker id="af" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0,1 L9,5 L0,9 z" fill="${color}"/></marker>
  </defs>`];
  for (const n of tops) {
    const a = n.id === mid;
    parts.push(`<g transform="translate(${n.x - 135}, 12)"><rect width="270" height="40" rx="10" fill="var(--bg2)" stroke="${a ? color : "var(--bd)"}" stroke-width="${a ? 2.4 : 1.2}"/><circle cx="16" cy="20" r="5" fill="${n.c}"/><text x="28" y="24" font-size="11.5" font-weight="700" fill="var(--fg)">${esc(n.label)}</text></g>`);
  }
  parts.push(`<path d="${pathD}" fill="none" stroke="${color}" stroke-opacity="0.2" stroke-width="7"/>`);
  parts.push(`<path d="${pathD}" fill="none" stroke="${color}" stroke-width="2.8" class="${isFo ? "dash-fo" : "dash-ok"}" marker-end="url(#af)"/>`);
  parts.push(`<circle r="4.8" fill="${color}"><animateMotion dur="${isFo ? "1.2s" : "1.7s"}" repeatCount="indefinite" path="${pathD}"/></circle>`);
  parts.push(`<g transform="translate(${mx - bw / 2}, 98)"><rect width="${bw}" height="24" rx="12" fill="var(--bg2)" stroke="${color}" stroke-width="1.3"/><text x="${bw / 2}" y="16" text-anchor="middle" font-size="11" font-weight="700" fill="${color}">${esc(badge.slice(0, 36))}</text></g>`);
  for (let i = 0; i < STAGES.length - 1; i++) {
    const a = STAGES[i], b = STAGES[i + 1], done = i < cur;
    parts.push(`<line x1="${a.x + 70}" y1="216" x2="${b.x - 70}" y2="216" stroke="${done ? "#10b981" : "var(--bd)"}" stroke-width="${done ? 2.6 : 1.8}" marker-end="${done ? "url(#ad)" : "url(#ai)"}"/>`);
  }
  for (const s of STAGES) {
    const done = s.idx < cur, active = s.idx === cur;
    const stroke = active ? color : (done ? "#10b981" : "var(--bd)");
    const icon = done ? "✓" : (active ? (isBlk ? "!" : "●") : String(s.idx + 1));
    parts.push(`<g transform="translate(${s.x - 68}, 180)">
      ${active ? `<rect x="-3" y="-3" width="142" height="78" rx="13" fill="none" stroke="${color}" class="pulse"/>` : ""}
      <rect width="136" height="72" rx="10" fill="var(--bg2)" stroke="${stroke}" stroke-width="${active ? 2.3 : 1.3}"/>
      <circle cx="18" cy="22" r="9" fill="${active ? color : (done ? "#10b981" : "var(--bd)")}"/>
      <text x="18" y="26" text-anchor="middle" font-size="10.5" font-weight="700" fill="#fff">${icon}</text>
      <text x="33" y="26" font-size="11.5" font-weight="700" fill="var(--fg)">${esc(s.title)}</text>
      <text x="12" y="49" font-size="10.5" fill="var(--fg2)">${esc(s.role)}</text>
      <text x="12" y="63" font-size="10" font-weight="600" fill="${active ? color : "var(--fg2)"}">${active ? (isBlk ? "阻断" : "进行中") : (done ? "已通过" : "待进入")}</text>
    </g>`);
  }
  svg.innerHTML = parts.join("");
}

function renderTasks() {
  const rows = (TOPO?.tasks || []).filter((t) => {
    if (TASK_FILTER === "all") return true;
    if (TASK_FILTER === "relevant") return !(t.state === "blocked" && t.block_kind === "ai_blocked");
    if (TASK_FILTER === "owner_decision") return t.state === "blocked" && t.block_kind === "owner_decision";
    if (TASK_FILTER === "ai_blocked") return t.state === "blocked" && t.block_kind === "ai_blocked";
    return t.state === TASK_FILTER;
  }).slice(0, 40);

  $("tlist").innerHTML = rows.length ? rows.map((t) => {
    const pCls = t.state === "blocked" ? (t.block_kind || "ai_blocked") : t.state;
    const pTxt = t.state === "blocked" ? (t.block_kind === "owner_decision" ? "🔴 需你拍板" : "🤖 AI 待处理") : (STATE_LABELS[t.state] || t.state);
    const acts = t.state !== "done"
      ? `<button class="btn" data-tact="retry" data-tid="${esc(t.id)}">重试</button><button class="btn" data-tact="accept" data-tid="${esc(t.id)}">验收</button>`
      : "";
    return `<div class="trow">
      <div class="trow-h"><span><b>${esc(t.id)}</b> <span class="tag ${esc(pCls)}">${esc(pTxt)}</span></span><span class="ctrls">${acts}</span></div>
      <div>${esc(t.title)}</div>
      <div class="muted">${esc(t.repo || "")}${t.diagnosis ? " · " + esc(t.diagnosis) : ""}</div>
    </div>`;
  }).join("") : `<div class="muted">当前筛选下无任务（AI 内部待处理项已自动归类隐藏）。</div>`;

  $("tlist").querySelectorAll("button[data-tact]").forEach((b) => {
    b.addEventListener("click", () => callMutate("mutate_task", { action: b.dataset.tact, id: b.dataset.tid }));
  });
}

app.ontoolresult = (result) => applyResult(result);
app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

document.addEventListener("DOMContentLoaded", async () => {
  $("reload").addEventListener("click", refresh);
  document.querySelectorAll("[data-tab]").forEach((b) => b.addEventListener("click", () => { TAB = b.dataset.tab; render(); }));
  document.querySelectorAll("[data-per]").forEach((b) => b.addEventListener("click", () => {
    PERIOD = b.dataset.per;
    document.querySelectorAll("[data-per]").forEach((x) => x.classList.toggle("on", x === b));
    renderTopology();
  }));
  $("tfilter").addEventListener("change", (e) => { TASK_FILTER = e.target.value; renderTasks(); });
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  if (!TOPO) await refresh();
  setInterval(refresh, 20000);
});
