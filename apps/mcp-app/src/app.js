import { App, applyDocumentTheme, applyHostStyleVariables } from "@modelcontextprotocol/ext-apps";

const STAGES = [
  { idx: 0, title: "规划定稿", role: "Win Claude / Linux Gemini", x: 92 },
  { idx: 1, title: "代码开发", role: "Linux Codex / 备路", x: 272 },
  { idx: 2, title: "检查 & CI", role: "Linux Hub", x: 452 },
  { idx: 3, title: "异构审查", role: "Codex / Claude", x: 632 },
  { idx: 4, title: "跨模型仲裁", role: "Linux Gemini", x: 812 },
  { idx: 5, title: "合入同步", role: "main + Handoff", x: 992 },
];
const ROLE_LABELS = { plan: "规划/统筹", develop: "代码开发", review: "独立审查", arbiter: "僵局仲裁" };
const STATE_LABELS = { running: "执行中", blocked: "待处理", review: "待验收", ready: "排队中", done: "已完成" };

let TOPO = null;
let ROADMAP = null;
let HUB_STATE = null;
let HUB_ERROR = null;
let GH_DATA = null;
let EXP_DATA = null;

let TAB = "overview";
let PERIOD = "today";
let PROJECT = "";
let TASK_FILTER = "relevant";
let FEISHU_FILTER = "open";
let GH_REPO = "";
let EXP_PROJ = "";
let CAN_SEND_MSG = false;

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTok = (n) => (!n ? "0" : n >= 1e6 ? (n / 1e6).toFixed(2) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "k" : String(n));
const fmtTime = (ts) => (ts ? new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" }) : "");
const fmtIso = (iso) => {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
  } catch {
    return iso;
  }
};

const app = new App({ name: "autoloop-monitor", version: "3.2.0" }, {});

function showErr(msg) {
  const el = $("err");
  el.textContent = msg || "";
  el.hidden = !msg;
}

function applyResult(res) {
  const sc = res?.structuredContent;
  if (!sc) return;
  if (sc.error) {
    showErr("请求失败：" + sc.error);
    return;
  }
  if (sc.hubError) {
    HUB_ERROR = sc.hubError;
    if (["overview", "topology", "tasks", "feishu"].includes(TAB)) {
      showErr("中台 13351 暂不可达（" + sc.hubError + "）— 「GitHub 实况 & 交接」与「实验 & 消融」仍可正常使用。");
    } else {
      showErr("");
    }
  } else {
    HUB_ERROR = null;
    showErr("");
  }
  if (sc.initialTab && !TOPO && !GH_DATA && !EXP_DATA) TAB = sc.initialTab;
  if (sc.initialProject && !TOPO) PROJECT = sc.initialProject;
  if (sc.topology) TOPO = sc.topology;
  if (sc.roadmap) ROADMAP = sc.roadmap;
  if (sc.state) HUB_STATE = sc.state;
  if (sc.github) GH_DATA = sc.github;
  if (sc.experiments) EXP_DATA = sc.experiments;
  render();
}

async function refreshHub() {
  $("status").textContent = "同步中…";
  try {
    applyResult(await app.callServerTool({ name: "get_autoloop_all", arguments: {} }));
    $("status").textContent = HUB_ERROR ? "中台离线" : "已同步 " + fmtTime(TOPO?.now || Date.now() / 1000);
  } catch (e) {
    $("status").textContent = "异常";
    showErr(e.message || String(e));
  }
}

async function loadTabData(tab, force = false) {
  if (tab === "github" && (force || !GH_DATA)) {
    $("status").textContent = "拉取 GitHub…";
    try {
      applyResult(await app.callServerTool({ name: "get_github_live", arguments: {} }));
      $("status").textContent = "GitHub 已同步 " + fmtTime(GH_DATA?.now);
    } catch (e) {
      showErr(e.message || String(e));
    }
  } else if (tab === "experiments" && (force || !EXP_DATA)) {
    $("status").textContent = "读取实验…";
    try {
      applyResult(await app.callServerTool({ name: "get_experiments", arguments: {} }));
      $("status").textContent = "实验已同步 " + fmtTime(EXP_DATA?.now);
    } catch (e) {
      showErr(e.message || String(e));
    }
  } else if (["overview", "topology", "tasks", "feishu"].includes(tab) && force) {
    await refreshHub();
  }
}

async function callMutate(name, args) {
  $("status").textContent = "更新中…";
  try {
    applyResult(await app.callServerTool({ name, arguments: args }));
    $("status").textContent = "已更新 " + fmtTime(TOPO?.now || Date.now() / 1000);
  } catch (e) {
    showErr(e.message || String(e));
  }
}

function render() {
  document.querySelectorAll("[data-tab]").forEach((b) => b.classList.toggle("on", b.dataset.tab === TAB));
  ["overview", "topology", "tasks", "feishu", "github", "experiments"].forEach((t) => {
    const sec = $("view-" + t);
    if (sec) sec.hidden = TAB !== t;
  });
  if (!["overview", "topology", "tasks", "feishu"].includes(TAB) && HUB_ERROR) showErr("");
  renderOverview();
  renderTopology();
  renderTasks();
  renderFeishu();
  renderGithubLive();
  renderExperiments();
}

// ---------- Tab 1: Overview & Roadmap ----------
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

  const openCards = (HUB_STATE?.cards || []).filter((c) => c.state === "open");
  const askCards = openCards.filter((c) => c.kind === "ask").length;

  const kpis = `
    <div class="kpis">
      <div class="kpi"><span class="k-lbl">总目标进度</span><b class="k-val">${pct}%</b><small>${doneCnt}/${allItems.length} 项</small></div>
      <div class="kpi"><span class="k-lbl">运行中</span><b class="k-val">${running + liveCount}</b><small>任务 ${running} · 规则 ${liveCount}</small></div>
      <div class="kpi ${ownerBlk || askCards ? "warn" : ""}"><span class="k-lbl">需你拍板 / 飞书卡</span><b class="k-val">${askCards} / ${openCards.length}</b><small>ask ${askCards} · 开放卡 ${openCards.length}</small></div>
      <div class="kpi"><span class="k-lbl">待验收</span><b class="k-val">${review}</b><small>Draft / Review PR</small></div>
    </div>`;

  const routeBar = TOPO
    ? `<div class="card"><div class="chead"><b>当前四角色路由 & 模型</b><div class="ctrls"><button class="btn" id="jump-feishu">飞书卡片 (${openCards.length}) →</button><button class="btn" id="jump-topo">三机拓扑 →</button><button class="btn" id="jump-gh">GitHub 实况 →</button></div></div>
    <div class="pills">${Object.entries(ROLE_LABELS)
      .map(([k, lbl]) => {
        const r = TOPO.routes?.[k] || {};
        const p = TOPO.role_profiles?.[k] || {};
        return `<span class="pill ${r.is_failover ? "fo" : ""}"><b>${lbl}</b> ${r.is_failover ? "⚡" : "●"} ${esc(r.selected || "-")} · <small>${esc(p.model || "")} (${esc(p.effort || "")})</small></span>`;
      })
      .join("")}</div></div>`
    : "";

  const rmHtml = ROADMAP
    ? `<div class="card">
    <div class="chead"><div><b>${esc(ROADMAP.title || "总目标路线图")}</b> <small class="muted">${esc(ROADMAP.subtitle || "")}</small></div><small class="muted">${esc(ROADMAP.updated_at || "")}</small></div>
    ${groups
      .map(
        (g) => `
      <div class="rm-group">
        <div class="rm-gtitle">${esc(g.title)}</div>
        ${(g.items || [])
          .map(
            (it) => `
          <label class="rm-item ${it.done ? "done" : ""}">
            <input type="checkbox" data-rm-id="${esc(it.id)}" ${it.done ? "checked" : ""}/>
            <span>${esc(it.title)}</span>
            ${it.tag ? `<span class="rm-tag">${esc(it.tag)}</span>` : ""}
          </label>`
          )
          .join("")}
      </div>`
      )
      .join("")}
  </div>`
    : `<div class="card muted">${HUB_ERROR ? "中台 13351 未连接；可直接切到顶部「GitHub 实况 & 交接」或「实验 & 消融」查看实时数据。" : "路线图加载中…"}</div>`;

  el.innerHTML = kpis + routeBar + rmHtml;
  const jf = $("jump-feishu");
  if (jf) jf.addEventListener("click", () => { TAB = "feishu"; render(); });
  const jt = $("jump-topo");
  if (jt) jt.addEventListener("click", () => { TAB = "topology"; render(); });
  const jg = $("jump-gh");
  if (jg) jg.addEventListener("click", () => { TAB = "github"; render(); loadTabData("github"); });
  el.querySelectorAll("input[data-rm-id]").forEach((cb) => {
    cb.addEventListener("change", () => callMutate("mutate_roadmap", { action: "toggle", id: cb.dataset.rmId }));
  });
}

// ---------- Tab 2: 3-Machine Topology ----------
function renderTopology() {
  if (!TOPO) return;
  const proj = (TOPO.projects || []).find((p) => p.id === PROJECT) || (TOPO.projects || [])[0];
  if (proj) PROJECT = proj.id;

  const activeSlot = proj?.active_slot;
  const isFo = !!proj?.is_failover;
  $("machines").innerHTML = (TOPO.machines || [])
    .map((m) => {
      const slots = (m.slots || [])
        .map((s) => {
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
        })
        .join("");
      return `<div class="mcard acc-${esc(m.accent || "blue")}"><div class="mhead"><b><i class="dot ${m.online ? "healthy" : "offline"}"></i> ${esc(m.label)}</b><span class="badge">${esc(m.role_badge)}</span></div><div class="slots">${slots}</div></div>`;
    })
    .join("");
  $("machines")
    .querySelectorAll("button[data-act]")
    .forEach((b) => {
      b.addEventListener("click", () => callMutate("mutate_topology", { action: "toggle_maintenance", slot_id: b.dataset.slot, enabled: b.dataset.en === "1" }));
    });

  $("ptabs").innerHTML = (TOPO.projects || [])
    .map((p) => `<button class="ptab ${p.id === PROJECT ? "on" : ""}" data-p="${esc(p.id)}">${esc(p.label)}</button>`)
    .join("");
  $("ptabs")
    .querySelectorAll(".ptab")
    .forEach((b) => b.addEventListener("click", () => { PROJECT = b.dataset.p; renderTopology(); }));

  renderSvg(proj);
  const t = proj?.active_task;
  $("taskbox").innerHTML = t
    ? `<span class="tag ${esc(t.state)}">${esc(STATE_LABELS[t.state] || t.state)}</span> <b>${esc(t.id)}</b> · ${esc(t.title)} <span class="muted">（${esc(proj.stage_label)} · ${esc(proj.active_slot || "-")}）</span>`
    : `<span class="muted">当前项目待命中</span>`;

  const allSlots = (TOPO.machines || []).flatMap((m) => m.slots || []);
  const forced = TOPO.forced_routes || {};
  const profiles = TOPO.role_profiles || {};
  const models = TOPO.model_options || ["gpt-6.3-astra", "gpt-6.2-sol", "agy-neon", "claude-opus-5-5"];
  const efforts = TOPO.effort_options || ["low", "medium", "high", "xhigh"];
  $("rctrls").innerHTML = Object.entries(ROLE_LABELS)
    .map(([role, label]) => {
      const cur = forced[role] || "";
      const prof = profiles[role] || {};
      const sOpts = [`<option value="">自动 (${esc(TOPO.routes?.[role]?.selected || "-")})</option>`]
        .concat(allSlots.map((s) => `<option value="${esc(s.id)}" ${cur === s.id ? "selected" : ""}>锁定 → ${esc(s.id)}</option>`))
        .join("");
      const mOpts = models.map((m) => `<option value="${esc(m)}" ${prof.model === m ? "selected" : ""}>${esc(m)}</option>`).join("");
      const eOpts = efforts.map((e) => `<option value="${esc(e)}" ${prof.effort === e ? "selected" : ""}>强度: ${esc(e)}</option>`).join("");
      return `<div class="rctrl"><label>${label}</label><select data-role="${esc(role)}">${sOpts}</select>
      <div class="prow"><select data-pm="${esc(role)}">${mOpts}</select><select data-pe="${esc(role)}">${eOpts}</select></div></div>`;
    })
    .join("");
  $("rctrls").querySelectorAll("select[data-role]").forEach((s) => s.addEventListener("change", () => callMutate("mutate_topology", { action: "force_route", role: s.dataset.role, slot_id: s.value || null })));
  $("rctrls").querySelectorAll("select[data-pm]").forEach((s) =>
    s.addEventListener("change", () => {
      const r = s.dataset.pm;
      const e = $("rctrls").querySelector(`select[data-pe="${r}"]`)?.value || "high";
      callMutate("mutate_topology", { action: "set_profile", role: r, model: s.value, effort: e });
    })
  );
  $("rctrls").querySelectorAll("select[data-pe]").forEach((s) =>
    s.addEventListener("change", () => {
      const r = s.dataset.pe;
      const m = $("rctrls").querySelector(`select[data-pm="${r}"]`)?.value || "";
      callMutate("mutate_topology", { action: "set_profile", role: r, model: m, effort: s.value });
    })
  );
}

function renderSvg(proj) {
  const svg = $("flow");
  if (!proj) { svg.innerHTML = ""; return; }
  const cur = proj.stage_idx ?? 0;
  const isFo = !!proj.is_failover;
  const isBlk = proj.active_task?.state === "blocked";
  const slot = proj.active_slot || "linux:codex";
  const color = isBlk ? "#ef4444" : isFo ? "#f97316" : "#3b82f6";
  const tops = [
    { id: "linux-5060", label: "Linux Hub (Codex/Gemini)", x: 190, c: "#3b82f6" },
    { id: "mac-main", label: "Mac (Gemini前台/大管家接力)", x: 542, c: "#8b5cf6" },
    { id: "windows-main", label: "Windows (Claude大管家)", x: 894, c: "#10b981" },
  ];
  const mid = slot.startsWith("mac:") ? "mac-main" : slot.startsWith("win:") ? "windows-main" : "linux-5060";
  const src = tops.find((n) => n.id === mid) || tops[0];
  const dst = STAGES[cur] || STAGES[0];
  const pathD = `M ${src.x} 54 C ${src.x} 116, ${dst.x} 116, ${dst.x} 174`;
  const badge = isFo ? `⚡切流 ${slot}` : `▶ ${slot} · ${proj.stage_label}`;
  const bw = Math.min(360, Math.max(150, badge.length * 8.5 + 22));
  const mx = (src.x + dst.x) / 2;

  const parts = [
    `<defs>
    <marker id="ad" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,1 L9,5 L0,9 z" fill="#10b981"/></marker>
    <marker id="ai" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,1 L9,5 L0,9 z" fill="#94a3b8"/></marker>
    <marker id="af" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0,1 L9,5 L0,9 z" fill="${color}"/></marker>
  </defs>`,
  ];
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
    const stroke = active ? color : done ? "#10b981" : "var(--bd)";
    const icon = done ? "✓" : active ? (isBlk ? "!" : "●") : String(s.idx + 1);
    parts.push(`<g transform="translate(${s.x - 68}, 180)">
      ${active ? `<rect x="-3" y="-3" width="142" height="78" rx="13" fill="none" stroke="${color}" class="pulse"/>` : ""}
      <rect width="136" height="72" rx="10" fill="var(--bg2)" stroke="${stroke}" stroke-width="${active ? 2.3 : 1.3}"/>
      <circle cx="18" cy="22" r="9" fill="${active ? color : done ? "#10b981" : "var(--bd)"}"/>
      <text x="18" y="26" text-anchor="middle" font-size="10.5" font-weight="700" fill="#fff">${icon}</text>
      <text x="33" y="26" font-size="11.5" font-weight="700" fill="var(--fg)">${esc(s.title)}</text>
      <text x="12" y="49" font-size="10.5" fill="var(--fg2)">${esc(s.role)}</text>
      <text x="12" y="63" font-size="10" font-weight="600" fill="${active ? color : "var(--fg2)"}">${active ? (isBlk ? "阻断" : "进行中") : done ? "已通过" : "待进入"}</text>
    </g>`);
  }
  svg.innerHTML = parts.join("");
}

// ---------- Tab 3: Tasks ----------
function renderTasks() {
  const rows = (TOPO?.tasks || [])
    .filter((t) => {
      if (TASK_FILTER === "all") return true;
      if (TASK_FILTER === "relevant") return !(t.state === "blocked" && t.block_kind === "ai_blocked");
      if (TASK_FILTER === "owner_decision") return t.state === "blocked" && t.block_kind === "owner_decision";
      if (TASK_FILTER === "ai_blocked") return t.state === "blocked" && t.block_kind === "ai_blocked";
      return t.state === TASK_FILTER;
    })
    .slice(0, 40);

  $("tlist").innerHTML = rows.length
    ? rows
        .map((t) => {
          const pCls = t.state === "blocked" ? t.block_kind || "ai_blocked" : t.state;
          const pTxt = t.state === "blocked" ? (t.block_kind === "owner_decision" ? "🔴 需你拍板" : "🤖 AI 待处理") : STATE_LABELS[t.state] || t.state;
          const acts =
            t.state !== "done"
              ? `<button class="btn" data-tact="retry" data-tid="${esc(t.id)}">重试</button><button class="btn" data-tact="accept" data-tid="${esc(t.id)}">验收</button>`
              : "";
          return `<div class="trow">
      <div class="trow-h"><span><b>${esc(t.id)}</b> <span class="tag ${esc(pCls)}">${esc(pTxt)}</span></span><span class="ctrls">${acts}</span></div>
      <div>${esc(t.title)}</div>
      <div class="muted">${esc(t.repo || "")}${t.diagnosis ? " · " + esc(t.diagnosis) : ""}</div>
    </div>`;
        })
        .join("")
    : `<div class="muted">当前筛选下无任务（AI 内部待处理项已自动归类隐藏）。</div>`;

  $("tlist")
    .querySelectorAll("button[data-tact]")
    .forEach((b) => {
      b.addEventListener("click", () => callMutate("mutate_task", { action: b.dataset.tact, id: b.dataset.tid }));
    });
}

// ---------- Tab 4: Feishu Cards Live & Auto-Analysis ----------
function analyzeFeishuCard(c, nowMs) {
  const txt = `${c.title || ""} ${c.text || ""}`;
  const createdMs = c.createdAt ? Date.parse(c.createdAt) : nowMs;
  const ageH = Math.max(0, (nowMs - createdMs) / 3600000);
  const ageStr = ageH >= 48 ? `${Math.floor(ageH / 24)} 天前` : ageH >= 1 ? `${Math.round(ageH)} 小时前` : `${Math.max(1, Math.round(ageH * 60))} 分钟前`;
  const stale = ageH >= 48;

  let cat = "general";
  let severity = c.kind === "ask" ? "high" : "med";
  let diagnosis = "待确认通知，核对内容后可直接点「已处理」。";
  let action = "查看正文并按需处理";

  if (/处理：|审查清单.*还没有写/.test(txt)) {
    cat = "checklist";
    severity = "high";
    diagnosis = "PR 正文「## Codex 审查」存在空的「处理：」行，被 delivery 门禁自动弹回。";
    action = "补填每条审查项的「处理：」说明（或写明不改理由）后重新触发交付。";
  } else if (/两轮审查仍有挡上线|不再自动审第三轮/.test(txt)) {
    cat = "deadlock";
    severity = "high";
    diagnosis = /UNAVAILABLE|timeout/i.test(txt)
      ? "连续 2 轮审查仍有挡上线项，且 Gemini 跨模型仲裁超时未能自动放行，需人工定夺。"
      : "连续 2 轮审查仍有挡上线项，已升级为负责人拍板。";
    action = "核对未闭环挡上线项：若属实则退回自动修复；若为过度吹毛求疵可人工放行。";
  } else if (/自动修复需要处理|启动失败或超时/.test(txt)) {
    cat = "autofix";
    severity = "high";
    diagnosis = "Codex 自动修复超时或启动异常，未产出新修复提交。";
    action = "建议先点「重新核实 / 重试」，若同一提交连续超时则手动查看 PR diff。";
  } else if (/\[高\]|审查清单待核实/.test(txt)) {
    cat = "high_finding";
    severity = "high";
    diagnosis = "Codex 分级审查拦截到高风险代码缺陷（已标出具体文件与行号）。";
    action = "确认是否已有 autofix PR 在修；若未自动修，可点击下方按钮让 Gemini 直接排查。";
  } else if (/连续\s*\d+\s*次自动处理没跑完|不再自动重试/.test(txt)) {
    cat = "retry_fail";
    severity = stale ? "low" : "med";
    const whyMatch = txt.match(/agent-autoloop why \d+/);
    diagnosis = stale
      ? `历史连续失败告警（${ageStr}），大概率已被后续更新或修复覆盖。`
      : `后台规则连续失败触发退避${whyMatch ? `（可用 \`${whyMatch[0]}\` 查完整栈）` : ""}。`;
    action = stale ? "确认当前线上已恢复后可直接归档/忽略。" : "排查对应规则错误或让 Gemini 远程跑 why 诊断。";
  } else if (stale) {
    cat = "stale";
    severity = "low";
    diagnosis = `卡片已滞留 ${ageStr}，建议核实是否已过时。`;
    action = "若对应 PR/任务已结束，直接标记已处理减少噪音。";
  }

  return { cat, severity, ageH, ageStr, stale, diagnosis, action };
}

function renderFeishu() {
  const el = $("view-feishu");
  if (!HUB_STATE) {
    el.innerHTML = `<div class="card muted">${HUB_ERROR ? "中台 13351 未连接，无法读取飞书卡片实况。" : "飞书卡片加载中…"}</div>`;
    return;
  }
  const nowMs = Date.now();
  const openRaw = (HUB_STATE.cards || []).map((c) => ({ ...c, _a: analyzeFeishuCard(c, nowMs) }));
  const recentRaw = (HUB_STATE.recentCards || []).slice(0, 20).map((c) => ({ ...c, _a: analyzeFeishuCard(c, nowMs) }));

  const askCnt = openRaw.filter((c) => c.kind === "ask").length;
  const highCnt = openRaw.filter((c) => c._a.severity === "high").length;
  const staleCnt = openRaw.filter((c) => c._a.stale).length;

  // Group summary by rule
  const byRule = {};
  for (const c of openRaw) {
    const r = c.rule || "其他";
    byRule[r] = (byRule[r] || 0) + 1;
  }
  const topRules = Object.entries(byRule)
    .sort((a, b) => b[1] - a[1])
    .slice(0, 6)
    .map(([r, n]) => `<span class="pill"><b>${esc(r)}</b> · ${n} 张</span>`)
    .join("");

  const kpis = `<div class="kpis">
    <div class="kpi ${openRaw.length ? "warn" : ""}"><span class="k-lbl">当前开放飞书卡</span><b class="k-val">${openRaw.length}</b><small>最近已处理 ${recentRaw.length} 张</small></div>
    <div class="kpi ${askCnt ? "warn" : ""}"><span class="k-lbl">🔴 需你拍板 (ask)</span><b class="k-val">${askCnt}</b><small>阻塞中，等待决策</small></div>
    <div class="kpi"><span class="k-lbl">⚠️ 高优先级缺陷/门禁</span><b class="k-val">${highCnt}</b><small>挡上线 / 缺处理说明</small></div>
    <div class="kpi"><span class="k-lbl">🕰️ 疑似陈旧 (&gt;48h)</span><b class="k-val">${staleCnt}</b><small>可清理的历史噪音</small></div>
  </div>`;

  const summaryCard = `<div class="card">
    <div class="chead">
      <b>🧠 自动聚合分析</b>
      <div class="ctrls">
        ${CAN_SEND_MSG ? `<button class="btn on" id="btn-ai-feishu-all">让 Gemini 深度汇总并给处置方案</button>` : ""}
        <button class="btn" id="btn-ref-feishu">↻ 刷新</button>
      </div>
    </div>
    <div class="pills" style="margin-bottom:6px">${topRules || `<span class="muted">当前无开放飞书卡片 🎉</span>`}</div>
    <div class="muted">${
      askCnt
        ? `优先处理 <b>${askCnt} 张 🔴 拍板卡</b>（含 PR 两轮审查挡上线/自动修复阻塞）；另有 ${staleCnt} 张超过 48 小时的历史通知可按需清理。`
        : openRaw.length
        ? `目前无阻塞拍板卡，${openRaw.length} 张均为过程通知/审查清单提醒。`
        : "全部飞书卡片已清零。"
    }</div>
  </div>`;

  let list = openRaw;
  if (FEISHU_FILTER === "ask") list = openRaw.filter((c) => c.kind === "ask");
  else if (FEISHU_FILTER === "high") list = openRaw.filter((c) => c._a.severity === "high");
  else if (FEISHU_FILTER === "stale") list = openRaw.filter((c) => c._a.stale);
  else if (FEISHU_FILTER === "recent") list = recentRaw;

  const filterBar = `<div class="chead">
    <b>📨 飞书卡片明细 (${list.length})</b>
    <div class="ptabs">
      <button class="ptab ${FEISHU_FILTER === "open" ? "on" : ""}" data-ff="open">全部开放 (${openRaw.length})</button>
      <button class="ptab ${FEISHU_FILTER === "ask" ? "on" : ""}" data-ff="ask">🔴 需拍板 (${askCnt})</button>
      <button class="ptab ${FEISHU_FILTER === "high" ? "on" : ""}" data-ff="high">⚠️ 高优先 (${highCnt})</button>
      <button class="ptab ${FEISHU_FILTER === "stale" ? "on" : ""}" data-ff="stale">🕰️ 陈旧 (${staleCnt})</button>
      <button class="ptab ${FEISHU_FILTER === "recent" ? "on" : ""}" data-ff="recent">✅ 最近已处理</button>
    </div>
  </div>`;

  const cardsHtml = list.length
    ? list
        .slice(0, 30)
        .map((c) => {
          const a = c._a;
          const badge =
            c.state !== "open"
              ? `<span class="tag done">已处理${c.choice ? " · " + esc(c.choice) : ""}</span>`
              : c.kind === "ask"
              ? `<span class="tag owner_decision">🔴 拍板卡</span>`
              : a.stale
              ? `<span class="tag ai_blocked">🕰️ 陈旧通知</span>`
              : `<span class="tag review">📣 通知</span>`;
          const opts = (c.options || []).length
            ? `<div class="pills" style="margin-top:4px">${c.options.map((o) => `<span class="rm-tag">${esc(o)}</span>`).join("")}</div>`
            : "";
          return `<div class="trow ${a.severity === "high" && c.state === "open" ? "hi-warn" : ""}">
            <div class="trow-h">
              <span><b>#${c.id}</b> ${badge} <b>${esc(c.title)}</b></span>
              <span class="ctrls">
                <span class="muted">${esc(c.rule || "")} · ${esc(a.ageStr)}</span>
                ${CAN_SEND_MSG ? `<button class="btn" data-ai-card="${c.id}">🤖 帮我分析</button>` : ""}
              </span>
            </div>
            <div class="diag-box"><b>自动分析：</b>${esc(a.diagnosis)}<br/><b>建议动作：</b>${esc(a.action)}</div>
            <pre class="pre">${esc((c.text || "").slice(0, 900))}</pre>
            ${opts}
          </div>`;
        })
        .join("")
    : `<div class="muted">当前筛选下无卡片。</div>`;

  el.innerHTML = kpis + summaryCard + `<div class="card">${filterBar}${cardsHtml}</div>`;

  const rb = $("btn-ref-feishu");
  if (rb) rb.addEventListener("click", () => loadTabData("feishu", true));
  const ab = $("btn-ai-feishu-all");
  if (ab) {
    ab.addEventListener("click", () => {
      const top = openRaw
        .slice(0, 8)
        .map((c) => `- #${c.id} [${c.kind}] ${c.title} (${c.rule}, ${c._a.ageStr}): ${(c.text || "").replace(/\s+/g, " ").slice(0, 140)}`)
        .join("\n");
      app.sendMessage({
        role: "user",
        content: [{ type: "text", text: `请帮我分析当前中台开放的飞书卡片（共 ${openRaw.length} 张，其中 ${askCnt} 张拍板卡），告诉我哪些需要我现在处理、哪些可以忽略，并给出具体下一步：\n${top}` }],
      });
    });
  }
  el.querySelectorAll("[data-ff]").forEach((b) => b.addEventListener("click", () => { FEISHU_FILTER = b.dataset.ff; renderFeishu(); }));
  el.querySelectorAll("[data-ai-card]").forEach((b) =>
    b.addEventListener("click", () => {
      const id = Number(b.dataset.aiCard);
      const card = openRaw.find((x) => x.id === id) || recentRaw.find((x) => x.id === id);
      if (!card) return;
      app.sendMessage({
        role: "user",
        content: [{ type: "text", text: `请帮我深度分析飞书卡片 #${card.id}（${card.title} / 规则：${card.rule}），查明根因并告诉我怎么处理：\n\n${(card.text || "").slice(0, 1500)}` }],
      });
    })
  );
}

// ---------- Tab 5: Unified GitHub Live (PRs + main HEAD) & Handoff Issue ----------
function renderGithubLive() {
  const el = $("view-github");
  if (!GH_DATA) {
    el.innerHTML = `<div class="card muted">点击上方标签加载 GitHub 仓库 PR 实况与 agent-handoff 交接板…</div>`;
    return;
  }
  const boards = GH_DATA.boards || [];
  if (!boards.length) { el.innerHTML = `<div class="card"><div class="chead"><b>🚀 GitHub 仓库实况 &amp; 跨端交接板</b><button class="btn" id="btn-ref-gh">↻ 刷新</button></div><div class="muted">请配置 <code>AUTOLOOP_GITHUB_REPOS=owner/repo</code> 或在 <code>~/.agent-autoloop/hub-config.json</code> 中登记 <code>repos</code>。</div></div>`; const rb=$("btn-ref-gh"); if(rb) rb.addEventListener("click",()=>loadTabData("github",true)); return; }
  const cur = boards.find((b) => b.repo === GH_REPO) || boards[0];
  if (cur) GH_REPO = cur.repo;

  const repoTabs = boards
    .map((b) => {
      const short = b.repo.split("/")[1] || b.repo;
      const prCnt = b.openPrs?.length || 0;
      const iss = b.issue ? `#${b.issue.number}` : "无板";
      return `<button class="ptab ${b.repo === GH_REPO ? "on" : ""}" data-grepo="${esc(b.repo)}">${esc(short)} · ${prCnt} PR · ${iss}</button>`;
    })
    .join("");

  // 1. Main HEAD + Open PRs + Recent Merged
  const headHtml = cur?.mainHead
    ? `<div class="trow"><div class="trow-h"><span><b>main</b> <code>${esc(cur.mainHead.sha)}</code> · ${esc(cur.mainHead.message)}</span><button class="btn" data-open-url="${esc(cur.mainHead.url)}">Commit ↗</button></div><div class="muted">更新于 ${esc(fmtIso(cur.mainHead.date))}</div></div>`
    : "";

  const openPrHtml = (cur?.openPrs || []).length
    ? cur.openPrs
        .map((pr) => {
          const c = pr.checks || { total: 0, pass: 0, fail: 0, pending: 0, items: [] };
          const ciTag = !c.total
            ? `<span class="tag ai_blocked">无 CI</span>`
            : c.fail > 0
            ? `<span class="tag owner_decision">✗ ${c.fail} 失败 (${c.pass}/${c.total})</span>`
            : c.pending > 0
            ? `<span class="tag review">⏳ 运行中 (${c.pass}/${c.total})</span>`
            : `<span class="tag done">✓ CI 全绿 (${c.pass}/${c.total})</span>`;
          const lbls = (pr.labels || []).map((l) => `<span class="rm-tag">${esc(l)}</span>`).join(" ");
          const checkPills = (c.items || [])
            .map((it) => `<span class="muted">${it.state === "pass" ? "✓" : it.state === "fail" ? "✗" : "⏳"} ${esc(it.name)}</span>`)
            .join(" · ");
          return `<div class="trow ${c.fail > 0 ? "" : "hi-row"}">
            <div class="trow-h">
              <span><b>PR #${pr.number}</b> ${pr.draft ? `<span class="tag ai_blocked">Draft</span>` : `<span class="tag">Ready</span>`} ${ciTag} ${lbls}</span>
              <button class="btn" data-open-url="${esc(pr.url)}">打开 PR ↗</button>
            </div>
            <div>${esc(pr.title)}</div>
            <div class="muted">分支 <code>${esc(pr.branch)}</code> (<code>${esc(pr.sha)}</code>) · @${esc(pr.author)} · ${esc(fmtIso(pr.updatedAt))}</div>
            ${checkPills ? `<div style="margin-top:2px">${checkPills}</div>` : ""}
          </div>`;
        })
        .join("")
    : `<div class="muted" style="margin:4px 0 8px">当前无 Open PR，主干干净。</div>`;

  const mergedHtml = (cur?.recentMerged || []).length
    ? `<div style="margin-top:8px"><div class="rm-gtitle">最近已合入 PR</div>${cur.recentMerged
        .map(
          (pr) => `<div class="trow">
          <div class="trow-h"><span><b>#${pr.number}</b> <span class="tag done">Merged</span> <code>${esc(pr.sha)}</code> · ${esc(pr.title)}</span><button class="btn" data-open-url="${esc(pr.url)}">↗</button></div>
          <div class="muted">合入于 ${esc(fmtIso(pr.mergedAt))} · @${esc(pr.author)}</div>
        </div>`
        )
        .join("")}</div>`
    : "";

  const prCard = `<div class="card">
    <div class="chead">
      <b>🚀 GitHub 仓库实况 &amp; PR 进程</b>
      <div class="ctrls"><div class="ptabs">${repoTabs}</div><button class="btn" id="btn-ref-gh">↻ 刷新</button></div>
    </div>
    ${cur?.error ? `<div class="err">${esc(cur.error)}</div>` : ""}
    ${headHtml}
    <div class="rm-gtitle" style="margin-top:8px">进行中的 PR (${(cur?.openPrs || []).length})</div>
    ${openPrHtml}
    ${mergedHtml}
  </div>`;

  // 2. Handoff Issue + SyncBox Relay (merged into the same tab!)
  const shortRepo = cur?.repo || GH_REPO;
  const issueRef = cur?.issue ? ` (#${cur.issue.number})` : "";
  const triggerIssue = `Read the latest comment on the agent-handoff issue${issueRef} in ${shortRepo} and post your full review/decision back as a comment.`;
  const triggerSync = "Read D:\\SyncBox\\inbox\\claude-brief.md and write your full response to D:\\SyncBox\\inbox\\claude-reply.md.";
  const sb = GH_DATA.syncbox || {};

  const issueComments = cur?.issue
    ? `<div class="chead" style="margin-top:8px">
        <span><b>#${cur.issue.number} ${esc(cur.issue.title)}</b> <span class="muted">共 ${cur.issue.totalComments} 条 · 更新于 ${esc(fmtIso(cur.issue.updatedAt))}</span></span>
        <button class="btn" data-open-url="${esc(cur.issue.url)}">在 GitHub 打开 ↗</button>
      </div>
      ${(cur.comments || []).length
        ? cur.comments
            .map(
              (c) => `<div class="trow">
                <div class="trow-h"><span><b>@${esc(c.author)}</b> <span class="muted">${esc(fmtIso(c.createdAt))}</span></span><button class="btn" data-open-url="${esc(c.url)}">查看 ↗</button></div>
                <pre class="pre">${esc(c.body)}</pre>
              </div>`
            )
            .join("")
        : `<div class="muted">暂无评论记录。</div>`}`
    : `<div class="muted" style="margin-top:6px">该仓库暂无开放的 agent-handoff Issue。</div>`;

  const handoffCard = `<div class="card">
    <div class="chead">
      <b>📌 跨端交接板（agent-handoff Issue &amp; 大管家接力）</b>
      ${CAN_SEND_MSG ? `<button class="btn on" id="btn-ask-summary">让 Gemini 读回并出中文简报</button>` : ""}
    </div>
    <div class="pills" style="margin-bottom:8px">
      <button class="btn" data-copy="${esc(triggerIssue)}">📋 复制 ${esc(shortRepo.split("/")[1] || shortRepo)}${esc(issueRef)} 触发词给 Win Claude</button>
      <button class="btn" data-copy="${esc(triggerSync)}">📋 复制 SyncBox 触发词给 Win Claude</button>
      <span class="muted" id="copy-hint"></span>
    </div>
    ${issueComments}
    <div class="machines" style="margin-top:10px;margin-bottom:0">
      <div class="mcard acc-purple">
        <div class="mhead"><b>SyncBox · claude-brief.md</b><span class="badge">${sb.brief?.exists ? fmtTime(sb.brief.mtime) + " · " + sb.brief.size + "B" : "未创建"}</span></div>
        <pre class="pre">${esc(sb.brief?.preview || "（暂无私密简报草稿）")}</pre>
      </div>
      <div class="mcard acc-emerald">
        <div class="mhead"><b>SyncBox · claude-reply.md</b><span class="badge">${sb.reply?.exists ? fmtTime(sb.reply.mtime) + " · " + sb.reply.size + "B" : "未创建"}</span></div>
        <pre class="pre">${esc(sb.reply?.preview || "（暂无大管家回复文件）")}</pre>
      </div>
    </div>
  </div>`;

  el.innerHTML = prCard + handoffCard;

  const rbtn = $("btn-ref-gh");
  if (rbtn) rbtn.addEventListener("click", () => loadTabData("github", true));
  const abtn = $("btn-ask-summary");
  if (abtn) {
    abtn.addEventListener("click", () => {
      app.sendMessage({ role: "user", content: [{ type: "text", text: `请读一下 ${GH_REPO} 的最新 agent-handoff 交接板、Open PR 状态和 SyncBox/inbox/claude-reply.md，给我一份简洁中文简报。` }] });
    });
  }
  el.querySelectorAll("[data-grepo]").forEach((b) => b.addEventListener("click", () => { GH_REPO = b.dataset.grepo; renderGithubLive(); }));
  el.querySelectorAll("[data-open-url]").forEach((b) => b.addEventListener("click", () => app.openLink({ url: b.dataset.openUrl })));
  el.querySelectorAll("[data-copy]").forEach((b) =>
    b.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(b.dataset.copy);
        const h = $("copy-hint");
        if (h) h.textContent = "✓ 已复制，直接贴到 Windows Claude 即可";
      } catch {
        const h = $("copy-hint");
        if (h) h.textContent = "复制失败，请手动复制";
      }
    })
  );
}

// ---------- Tab 6: Experiments & Ablations (Config-Driven) ----------
function renderExperiments() {
  const el = $("view-experiments");
  if (!EXP_DATA) {
    el.innerHTML = `<div class="card muted">点击上方标签读取实验对比 JSON…</div>`;
    return;
  }
  const projects = EXP_DATA.projects || [];
  if (!projects.length) {
    el.innerHTML = `<div class="card"><div class="chead"><b>实验 &amp; 消融对比</b><button class="btn" id="btn-ref-exp">↻ 刷新</button></div><div class="muted">未发现 <code>~/.agent-autoloop/experiments.json</code>（或环境变量 <code>AUTOLOOP_EXPERIMENTS_FILE</code>）。按 README 格式写入 JSON 即可自动渲染对比进度条。</div></div>`;
    const rb = $("btn-ref-exp");
    if (rb) rb.addEventListener("click", () => loadTabData("experiments", true));
    return;
  }
  const cur = projects.find((p) => p.id === EXP_PROJ) || projects[0];
  EXP_PROJ = cur.id;
  const head = `<div class="card"><div class="chead">
    <div class="ptabs">${projects.map((p) => `<button class="ptab ${p.id === EXP_PROJ ? "on" : ""}" data-eproj="${esc(p.id)}">${esc(p.label || p.id)}</button>`).join("")}</div>
    <button class="btn" id="btn-ref-exp">↻ 刷新</button>
  </div></div>`;
  const body = (cur.groups || []).map((g) => `<div class="card"><div class="chead"><b>${esc(g.title)}</b></div>${(g.rows || []).map((r) => `<div class="trow ${r.highlight ? "hi-row" : ""}"><div class="trow-h"><b>${esc(r.arm)}</b><span class="tag ${r.sr >= 75 ? "done" : r.sr >= 40 ? "review" : "owner_decision"}">SR ${r.sr}%</span></div><div class="bar"><div class="fill ${r.sr < 40 ? "hi" : ""}" style="width:${Math.min(100, r.sr)}%"></div></div><div class="muted">${esc(r.detail || "")}</div></div>`).join("")}</div>`).join("");
  el.innerHTML = head + body;
  const rb = $("btn-ref-exp");
  if (rb) rb.addEventListener("click", () => loadTabData("experiments", true));
  el.querySelectorAll("[data-eproj]").forEach((b) => b.addEventListener("click", () => { EXP_PROJ = b.dataset.eproj; renderExperiments(); }));
}

app.ontoolresult = (result) => applyResult(result);
app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

document.addEventListener("DOMContentLoaded", async () => {
  $("reload").addEventListener("click", () => loadTabData(TAB, true));
  document.querySelectorAll("[data-tab]").forEach((b) =>
    b.addEventListener("click", () => {
      TAB = b.dataset.tab;
      render();
      loadTabData(TAB, false);
    })
  );
  document.querySelectorAll("[data-per]").forEach((b) =>
    b.addEventListener("click", () => {
      PERIOD = b.dataset.per;
      document.querySelectorAll("[data-per]").forEach((x) => x.classList.toggle("on", x === b));
      renderTopology();
    })
  );
  $("tfilter").addEventListener("change", (e) => {
    TASK_FILTER = e.target.value;
    renderTasks();
  });
  await app.connect();
  CAN_SEND_MSG = !!app.getHostCapabilities()?.message;
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  if (!TOPO) await refreshHub();
  setInterval(() => {
    if (["overview", "topology", "tasks", "feishu"].includes(TAB)) refreshHub();
  }, 20000);
});
