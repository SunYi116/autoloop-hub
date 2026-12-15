import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

const STAGES = [
  { idx: 0, title: "规划定稿", role: "Win Claude / Mac Gemini", x: 92 },
  { idx: 1, title: "代码开发", role: "Linux Codex / 备路", x: 272 },
  { idx: 2, title: "检查 & CI", role: "Linux 5060", x: 452 },
  { idx: 3, title: "异构审查", role: "Codex / Claude", x: 632 },
  { idx: 4, title: "跨模型仲裁", role: "Gemini", x: 812 },
  { idx: 5, title: "合入同步", role: "main + README", x: 992 },
];
const ROLE_LABELS = { plan: "规划", develop: "开发", review: "审查", arbiter: "仲裁" };
const STATE_LABELS = { running: "执行中", blocked: "待决策", review: "待验收", ready: "排队中", done: "已完成" };

let DATA = null;
let PERIOD = "today";
let PROJECT = "fleet-vla";

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTok = (n) => (!n ? "0" : n >= 1e6 ? (n / 1e6).toFixed(2) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "k" : String(n));
const fmtTime = (ts) => (ts ? new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" }) : "");

const app = new App({ name: "autoloop-monitor", version: "1.0.0" }, {});

function showErr(msg) {
  const el = $("err");
  el.textContent = msg || "";
  el.hidden = !msg;
}

function applyResult(res) {
  const sc = res?.structuredContent;
  if (!sc) return;
  if (sc.error) {
    showErr("连接 13351 中台失败：" + sc.error);
    return;
  }
  showErr("");
  if (sc.initialProject) PROJECT = sc.initialProject;
  if (sc.topology) {
    DATA = sc.topology;
    render();
  }
}

async function refresh() {
  $("status").textContent = "同步中…";
  try {
    const res = await app.callServerTool({ name: "get_topology", arguments: {} });
    applyResult(res);
    $("status").textContent = "已同步 " + fmtTime(DATA?.now);
  } catch (e) {
    $("status").textContent = "异常";
    showErr(e.message || String(e));
  }
}

async function mutate(payload) {
  $("status").textContent = "切换中…";
  try {
    const res = await app.callServerTool({ name: "mutate_topology", arguments: payload });
    applyResult(res);
    $("status").textContent = "已更新 " + fmtTime(DATA?.now);
  } catch (e) {
    showErr(e.message || String(e));
  }
}

function render() {
  if (!DATA) return;
  const proj = (DATA.projects || []).find((p) => p.id === PROJECT) || (DATA.projects || [])[0];
  if (proj) PROJECT = proj.id;

  // Route summary pills
  const routes = DATA.routes || {};
  $("routes").innerHTML = Object.entries(ROLE_LABELS).map(([k, label]) => {
    const r = routes[k] || {};
    const cls = r.is_failover ? "pill fo" : "pill";
    return `<span class="${cls}"><b>${label}</b> ${r.is_failover ? "⚡" : "●"} ${esc(r.selected || "-")}</span>`;
  }).join("");

  // 3-machine cards with embedded per-account usage
  const activeSlot = proj?.active_slot;
  const isFo = !!proj?.is_failover;
  $("machines").innerHTML = (DATA.machines || []).map((m) => {
    const slots = (m.slots || []).map((s) => {
      const u = s.usage?.[PERIOD] || { rounds: 0, tokens: 0 };
      const act = s.id === activeSlot;
      const cls = ["slot", "st-" + s.status, act ? (isFo ? "act-fo" : "act") : ""].filter(Boolean).join(" ");
      const pct = s.quota_pct;
      const bar = pct != null ? `<div class="bar"><div class="fill ${pct >= 85 ? "hi" : ""}" style="width:${Math.min(100, pct)}%"></div></div>` : "";
      const btn = s.maintenance
        ? `<button class="btn warn" data-act="maint" data-slot="${esc(s.id)}" data-en="0">恢复</button>`
        : `<button class="btn" data-act="maint" data-slot="${esc(s.id)}" data-en="1">置灰</button>`;
      return `
        <div class="${cls}">
          <div class="slot-h">
            <span><i class="dot ${esc(s.status)}"></i><b>${esc(s.label)}</b> <small>${esc(s.account_label || "")}</small></span>
            ${btn}
          </div>
          <div class="slot-m">
            <span>${esc(s.reason)}${act ? (isFo ? " · ⚡备路" : " · ▶主路") : ""}</span>
            <span>${u.rounds} 轮 · ${fmtTok(u.tokens)} tok${pct != null ? ` · ${pct}%` : ""}</span>
          </div>
          ${bar}
        </div>`;
    }).join("");
    return `
      <div class="mcard acc-${esc(m.accent || "blue")}">
        <div class="mhead"><b><i class="dot ${m.online ? "healthy" : "offline"}"></i> ${esc(m.label)}</b><span class="badge">${esc(m.role_badge)}</span></div>
        <div class="slots">${slots}</div>
      </div>`;
  }).join("");

  $("machines").querySelectorAll("button[data-act]").forEach((b) => {
    b.addEventListener("click", () => mutate({ action: "toggle_maintenance", slot_id: b.dataset.slot, enabled: b.dataset.en === "1" }));
  });

  // Project tabs
  $("ptabs").innerHTML = (DATA.projects || []).map((p) =>
    `<button class="ptab ${p.id === PROJECT ? "on" : ""}" data-p="${esc(p.id)}">${esc(p.label)}</button>`
  ).join("");
  $("ptabs").querySelectorAll(".ptab").forEach((b) => {
    b.addEventListener("click", () => { PROJECT = b.dataset.p; render(); });
  });

  // Animated 3-model SVG flow
  renderSvg(proj);

  // Active task summary
  const t = proj?.active_task;
  $("taskbox").innerHTML = t
    ? `<span class="tag ${esc(t.state)}">${esc(STATE_LABELS[t.state] || t.state)}</span> <b>${esc(t.id)}</b> · ${esc(t.title)} <span class="muted">（${esc(proj.stage_label)} · ${esc(proj.active_slot || "-")}）</span>`
    : `<span class="muted">当前项目待命中</span>`;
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
    const a = STAGES[i], b = STAGES[i + 1];
    const done = i < cur;
    parts.push(`<line x1="${a.x + 70}" y1="216" x2="${b.x - 70}" y2="216" stroke="${done ? "#10b981" : "var(--bd)"}" stroke-width="${done ? 2.6 : 1.8}" marker-end="${done ? "url(#ad)" : "url(#ai)"}"/>`);
  }

  for (const s of STAGES) {
    const done = s.idx < cur;
    const active = s.idx === cur;
    const stroke = active ? color : (done ? "#10b981" : "var(--bd)");
    const icon = done ? "✓" : (active ? (isBlk ? "!" : "●") : String(s.idx + 1));
    parts.push(`<g transform="translate(${s.x - 68}, 180)">
      ${active ? `<rect x="-3" y="-3" width="142" height="78" rx="13" fill="none" stroke="${color}" class="pulse"/>` : ""}
      <rect width="136" height="72" rx="10" fill="var(--bg2)" stroke="${stroke}" stroke-width="${active ? 2.3 : 1.3}"/>
      <circle cx="18" cy="22" r="9" fill="${active ? color : (done ? "#10b981" : "var(--bd)")}"/>
      <text x="18" y="26" text-anchor="middle" font-size="10.5" font-weight="700" fill="#fff">${icon}</text>
      <text x="33" y="26" font-size="11.5" font-weight="700" fill="var(--fg)">${esc(s.title)}</text>
      <text x="12" y="49" font-size="10.5" fill="var(--fg2)">${esc(s.role)}</text>
      <text x="12" y="63" font-size="10" font-weight="600" fill="${active ? color : "var(--fg2)"}">${active ? (isBlk ? "阻断/待决策" : "进行中") : (done ? "已通过" : "待进入")}</text>
    </g>`);
  }
  svg.innerHTML = parts.join("");
}

app.ontoolresult = (result) => applyResult(result);
app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

document.addEventListener("DOMContentLoaded", async () => {
  $("reload").addEventListener("click", refresh);
  document.querySelectorAll("[data-per]").forEach((b) => {
    b.addEventListener("click", () => {
      PERIOD = b.dataset.per;
      document.querySelectorAll("[data-per]").forEach((x) => x.classList.toggle("on", x === b));
      render();
    });
  });
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  if (!DATA) await refresh();
  setInterval(refresh, 20000);
});
