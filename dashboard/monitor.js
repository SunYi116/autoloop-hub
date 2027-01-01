(() => {
  const STAGES = [
    { idx: 0, title: "规划与定稿", role: "Win Claude / Mac Gemini", roleKey: "plan", x: 95 },
    { idx: 1, title: "代码开发", role: "Linux Codex / 备路", roleKey: "develop", x: 280 },
    { idx: 2, title: "检查 & VM CI", role: "Linux Hub 执行", roleKey: "develop", x: 465 },
    { idx: 3, title: "独立异构审查", role: "异构 Codex / Claude", roleKey: "review", x: 650 },
    { idx: 4, title: "跨模型仲裁", role: "Gemini 仲裁官", roleKey: "arbiter", x: 835 },
    { idx: 5, title: "合入与同步", role: "main + README", roleKey: "plan", x: 1020 },
  ];
  const ROLE_LABELS = { plan: "规划统筹", develop: "代码开发", review: "独立审查", arbiter: "僵局仲裁" };
  const STATE_LABELS = { running: "执行中", blocked: "待决策", review: "待验收", ready: "排队中", done: "已完成" };

  let DATA = null;
  let CSRF = "";
  let PERIOD = "today";
  let SELECTED_PROJECT = "";
  let TASK_FILTER = "relevant";

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmtTokens = (n) => {
    if (!n) return "0";
    if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
    return String(n);
  };
  const fmtTime = (ts) => {
    if (!ts) return "";
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" });
  };

  function slotProgressSvg(pct) {
    const v = Math.max(0, Math.min(100, Number(pct) || 0));
    const w = 220, h = 5;
    const fillW = Math.round((v / 100) * w);
    const color = v >= 85 ? "#fe6e15" : "#7c3aed";
    const notch = fillW > 6 ? `<rect x="1" y="1" width="3" height="3" rx="1" fill="#ffffff"/>` : "";
    return `<svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}" preserveAspectRatio="none" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(v)}"><rect x="0" y="0" width="${w}" height="${h}" rx="2" fill="#e5e7eb"/>${fillW > 0 ? `<rect x="0" y="0" width="${fillW}" height="${h}" rx="2" fill="${color}"/>` : ""}${notch}</svg>`;
  }

  async function ensureCsrf() {
    if (CSRF) return CSRF;
    const r = await fetch("/api/session");
    const j = await r.json();
    CSRF = j.csrf || "";
    return CSRF;
  }

  async function mutate(payload) {
    const token = await ensureCsrf();
    const r = await fetch("/api/topology", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": token },
      body: JSON.stringify(payload),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.error || "操作失败");
    }
    DATA = await r.json();
    render();
  }

  async function load() {
    $("connection").textContent = "同步中";
    try {
      const r = await fetch("/api/topology");
      if (!r.ok) throw new Error("HTTP " + r.status);
      DATA = await r.json();
      $("monitor-error").hidden = true;
      $("connection").textContent = "已连接";
      $("connection").classList.remove("offline");
      $("updated").textContent = "最后刷新 " + fmtTime(DATA.now);
      if (DATA.projects && DATA.projects.length && !DATA.projects.some((p) => p.id === SELECTED_PROJECT)) {
        SELECTED_PROJECT = DATA.projects[0].id;
      }
      render();
    } catch (e) {
      $("connection").textContent = "连接异常";
      $("connection").classList.add("offline");
      $("monitor-error").textContent = "读取三机拓扑失败：" + e.message;
      $("monitor-error").hidden = false;
    }
  }

  function render() {
    if (!DATA) return;
    const proj = (DATA.projects || []).find((p) => p.id === SELECTED_PROJECT) || (DATA.projects || [])[0];
    const cnt = $("nav-cnt-tasks");
    if (cnt) cnt.textContent = String((DATA.tasks || []).filter((t) => t.state !== "done" && t.state !== "cancelled").length);
    renderRouteSummary();
    renderMachines(proj);
    renderProjectTabs();
    renderFlowSvg(proj);
    renderActiveTaskCard(proj);
    renderRouteControls();
    renderEvents();
    renderTasks();
  }

  function renderRouteSummary() {
    const routes = DATA.routes || {};
    $("route-summary").innerHTML = Object.entries(ROLE_LABELS).map(([k, label]) => {
      const r = routes[k] || {};
      const cls = r.is_failover ? "route-pill failover" : "route-pill";
      const dotCls = r.is_failover ? "dot degraded" : "dot healthy";
      const tag = r.forced ? "锁定 · " : (r.is_failover ? "切流 · " : "");
      return `<div class="${cls}"><span class="${dotCls}"></span><span class="role-k">${label}</span><span>${tag}${esc(r.selected || "无可用")}</span></div>`;
    }).join("");
  }

  function machineBadge(accent, label) {
    const map = { blue: "blue", purple: "charcoal", emerald: "emerald" };
    const cls = map[accent] || "charcoal";
    const ch = (label || "M").trim().charAt(0).toUpperCase();
    return `<span class="micro-badge letter ${cls}">${esc(ch)}</span>`;
  }

  function renderMachines(proj) {
    const activeSlot = proj ? proj.active_slot : null;
    const isFailover = proj ? proj.is_failover : false;
    const activeMachine = (DATA.machines || []).find((m) => (m.slots || []).some((s) => s.id === activeSlot));

    $("machines-grid").innerHTML = (DATA.machines || []).map((m) => {
      const mActive = activeMachine && activeMachine.id === m.id ? "active-machine" : "";
      const slotsHtml = (m.slots || []).map((s) => {
        const u = (s.usage && s.usage[PERIOD]) || { rounds: 0, tokens: 0, cost: 0 };
        const isAct = s.id === activeSlot;
        const cardCls = [
          "slot-card",
          "status-" + s.status,
          isAct ? (isFailover ? "is-failover-slot" : "is-active-slot") : "",
        ].filter(Boolean).join(" ");
        const pct = s.quota_pct;
        const barHtml = pct !== null && pct !== undefined ? slotProgressSvg(pct) : "";
        const resetStr = s.cooldown_until ? ` · 冷却至 ${fmtTime(s.cooldown_until)}` : (s.quota_resets ? ` · 重置 ${fmtTime(s.quota_resets)}` : "");
        const maintBtn = s.maintenance
          ? `<button class="slot-btn warn" type="button" data-act="maint" data-slot="${esc(s.id)}" data-en="0">恢复上线</button>`
          : `<button class="slot-btn" type="button" data-act="maint" data-slot="${esc(s.id)}" data-en="1">维护置灰</button>`;
        const clearBtn = s.status === "cooldown"
          ? `<button class="slot-btn" type="button" data-act="clear" data-slot="${esc(s.id)}">清冷却</button>`
          : "";
        const activeTag = isAct ? (isFailover ? " · 当前备路" : " · 当前主路") : "";
        return `
          <div class="${cardCls}">
            <div class="slot-top">
              <div class="slot-name">
                <span class="dot ${esc(s.status)}"></span>
                <div class="slot-name-text">
                  <span class="slot-label-main">${esc(s.label)}</span>
                  <span class="slot-account">${esc(s.account_label || s.account_pool)}</span>
                </div>
              </div>
              <div class="slot-actions">${clearBtn}${maintBtn}</div>
            </div>
            ${barHtml}
            <div class="slot-meta">
              <span>${esc(s.reason)}${esc(resetStr)}${activeTag}</span>
              <span>${u.rounds} 轮 · ${fmtTokens(u.tokens)} tok${pct !== null && pct !== undefined ? ` · ${pct}%` : ""}</span>
            </div>
          </div>`;
      }).join("");

      return `
        <div class="machine-card ${mActive}">
          <div class="machine-head">
            <div class="machine-title">
              ${machineBadge(m.accent, m.label)}
              <span>${esc(m.label)}</span>
              <span class="dot ${m.online ? "healthy" : "offline"}"></span>
            </div>
            <span class="machine-badge">${esc(m.role_badge)}</span>
          </div>
          <div class="slot-list">${slotsHtml}</div>
        </div>`;
    }).join("");

    $("machines-grid").querySelectorAll("button[data-act]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          if (btn.dataset.act === "maint") {
            await mutate({ action: "toggle_maintenance", slot_id: btn.dataset.slot, enabled: btn.dataset.en === "1" });
          } else if (btn.dataset.act === "clear") {
            await mutate({ action: "clear_cooldown", slot_id: btn.dataset.slot });
          }
        } catch (e) {
          $("monitor-error").textContent = e.message;
          $("monitor-error").hidden = false;
        }
      });
    });
  }

  function renderProjectTabs() {
    $("project-tabs").innerHTML = (DATA.projects || []).map((p) => {
      const act = p.id === SELECTED_PROJECT ? "active" : "";
      const busy = (p.counts.running || 0) + (p.counts.blocked || 0);
      return `<button type="button" class="seg ${act}" data-proj="${esc(p.id)}">${esc(p.label)} <span class="seg-cnt">${busy}</span></button>`;
    }).join("");
    $("project-tabs").querySelectorAll("[data-proj]").forEach((b) => {
      b.addEventListener("click", () => {
        SELECTED_PROJECT = b.dataset.proj;
        render();
      });
    });
  }

  function renderFlowSvg(proj) {
    const svg = $("flow-svg");
    if (!proj) { svg.innerHTML = ""; return; }
    const cur = proj.stage_idx ?? 0;
    const isFailover = !!proj.is_failover;
    const isBlocked = proj.active_task && proj.active_task.state === "blocked";
    const activeSlot = proj.active_slot || "linux:codex";

    const topNodes = [
      { id: "linux-hub", label: "Linux Hub · Codex / Gemini / DSH", x: 200, color: "#194afb" },
      { id: "mac-main", label: "Mac · Gemini 前台 / 备路 Codex", x: 560, color: "#111111" },
      { id: "windows-main", label: "Windows · Claude 统筹", x: 920, color: "#16a34a" },
    ];
    const activeMachineId = activeSlot.startsWith("mac:") ? "mac-main" : (activeSlot.startsWith("win:") ? "windows-main" : "linux-hub");
    const srcNode = topNodes.find((n) => n.id === activeMachineId) || topNodes[0];
    const dstStage = STAGES[cur] || STAGES[0];
    const flowColor = isBlocked ? "#c4262e" : (isFailover ? "#fe6e15" : "#194afb");

    const parts = [
      `<defs>
        <marker id="arr-done" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,1 L9,5 L0,9 z" fill="#16a34a"/></marker>
        <marker id="arr-idle" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,1 L9,5 L0,9 z" fill="#d2d2d2"/></marker>
        <marker id="arr-flow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,1 L9,5 L0,9 z" fill="${flowColor}"/></marker>
      </defs>`,
    ];

    for (const n of topNodes) {
      const active = n.id === activeMachineId;
      parts.push(`
        <g transform="translate(${n.x - 146}, 16)">
          <rect width="292" height="42" rx="10" fill="#ffffff" stroke="${active ? flowColor : "#e5e7eb"}" stroke-width="${active ? 1.6 : 1}"/>
          <circle cx="18" cy="21" r="4.5" fill="${n.color}"/>
          <text x="31" y="25" font-size="12.5" font-weight="500" fill="#111111">${esc(n.label)}</text>
        </g>`);
    }

    const sx = srcNode.x, sy = 58;
    const dx = dstStage.x, dy = 180;
    const pathD = `M ${sx} ${sy} C ${sx} 122, ${dx} 122, ${dx} ${dy}`;
    const lineCls = isFailover ? "flow-line-failover" : "flow-line-active";
    parts.push(`
      <path d="${pathD}" fill="none" stroke="${flowColor}" stroke-opacity="0.12" stroke-width="6" stroke-linecap="round"/>
      <path d="${pathD}" fill="none" stroke="${flowColor}" stroke-width="2" class="${lineCls}" marker-end="url(#arr-flow)"/>
      <circle r="4" fill="${flowColor}">
        <animateMotion dur="${isFailover ? "1.4s" : "1.9s"}" repeatCount="indefinite" path="${pathD}"/>
      </circle>`);

    const mx = (sx + dx) / 2, my = 118;
    const badgeText = isFailover
      ? `切流 ${activeSlot}${proj.failover_reason ? " · " + proj.failover_reason : ""}`
      : `${activeSlot} · ${proj.stage_label}`;
    const bw = Math.min(380, Math.max(150, badgeText.length * 8.4 + 26));
    parts.push(`
      <g transform="translate(${mx - bw / 2}, ${my - 13})">
        <rect width="${bw}" height="24" rx="6" fill="#ffffff" stroke="${flowColor}" stroke-width="1.2"/>
        <text x="${bw / 2}" y="15.5" text-anchor="middle" font-size="11" font-weight="600" fill="${flowColor}">${esc(badgeText.slice(0, 42))}</text>
      </g>`);

    for (let i = 0; i < STAGES.length - 1; i++) {
      const a = STAGES[i], b = STAGES[i + 1];
      const done = i < cur;
      const stroke = done ? "#16a34a" : "#e5e7eb";
      const marker = done ? "url(#arr-done)" : "url(#arr-idle)";
      parts.push(`<line x1="${a.x + 74}" y1="226" x2="${b.x - 74}" y2="226" stroke="${stroke}" stroke-width="${done ? 1.8 : 1.2}" marker-end="${marker}"/>`);
    }

    for (const s of STAGES) {
      const done = s.idx < cur;
      const active = s.idx === cur;
      const stroke = active ? flowColor : (done ? "rgba(22,163,74,0.45)" : "#e5e7eb");
      const icon = done ? "✓" : String(s.idx + 1);
      const badgeFill = active ? flowColor : (done ? "#16a34a" : "#f2f4f7");
      const badgeTextFill = (active || done) ? "#ffffff" : "#5e5e60";
      parts.push(`
        <g transform="translate(${s.x - 73}, 187)">
          <rect width="146" height="78" rx="10" fill="#ffffff" stroke="${stroke}" stroke-width="${active ? 1.6 : 1}"/>
          <circle cx="20" cy="24" r="9.5" fill="${badgeFill}"/>
          <text x="20" y="27.5" text-anchor="middle" font-size="10.5" font-weight="600" fill="${badgeTextFill}">${icon}</text>
          <text x="36" y="27.5" font-size="12.5" font-weight="600" fill="#111111">${esc(s.title)}</text>
          <text x="13" y="51" font-size="10.5" fill="#6b7280">${esc(s.role)}</text>
          <text x="13" y="67" font-size="10.5" font-weight="600" fill="${active ? flowColor : (done ? "#187a33" : "#9ca3af")}">${active ? (isBlocked ? "阻断待决" : "正在执行") : (done ? "已通过" : "待进入")}</text>
        </g>`);
    }

    svg.innerHTML = parts.join("");
  }

  function renderActiveTaskCard(proj) {
    const el = $("active-task-card");
    if (!proj || !proj.active_task) {
      el.innerHTML = `<span class="muted">当前项目暂无活跃任务，处于待命状态。</span>`;
      return;
    }
    const t = proj.active_task;
    const prLink = t.pr ? ` · <a href="${esc(t.pr)}" target="_blank" rel="noopener">查看 PR ↗</a>` : "";
    const diag = t.diagnosis ? `<div class="muted mt-xs">诊断：${esc(t.diagnosis)}</div>` : "";
    const fo = proj.is_failover ? `<span class="status-pill warn ml-xs">已切流 ${esc(proj.active_slot)}</span>` : "";
    el.innerHTML = `
      <div>
        <span class="status-pill ${esc(t.state)}">${esc(STATE_LABELS[t.state] || t.state)}</span>${fo}
        <span class="task-title ml-sm">${esc(t.id)} · ${esc(t.title)}</span>${prLink}
        ${diag}
      </div>
      <div class="muted tnum">阶段 ${esc(proj.stage_label)} · 槽位 ${esc(proj.active_slot || "-")} · 尝试 ${t.attempts || 0} 次</div>`;
  }

  function renderRouteControls() {
    const allSlots = (DATA.machines || []).flatMap((m) => m.slots || []);
    const forced = DATA.forced_routes || {};
    const profiles = DATA.role_profiles || {};
    const models = DATA.model_options || ["gpt-6.3-astra", "gpt-6.2-sol", "agy-neon", "claude-opus-5-5"];
    const efforts = DATA.effort_options || ["low", "medium", "high", "xhigh"];
    $("route-controls").innerHTML = Object.entries(ROLE_LABELS).map(([role, label]) => {
      const cur = forced[role] || "";
      const prof = profiles[role] || {};
      const opts = [`<option value="">自动 (${esc((DATA.routes[role] || {}).selected || "-")})</option>`]
        .concat(allSlots.map((s) => `<option value="${esc(s.id)}" ${cur === s.id ? "selected" : ""}>锁定 → ${esc(s.id)}</option>`))
        .join("");
      const mOpts = models.map((m) => `<option value="${esc(m)}" ${prof.model === m ? "selected" : ""}>${esc(m)}</option>`).join("");
      const eOpts = efforts.map((e) => `<option value="${esc(e)}" ${prof.effort === e ? "selected" : ""}>强度 ${esc(e)}</option>`).join("");
      return `<div class="route-ctrl">
        <label>${label}</label>
        <div class="route-ctrl-fields">
          <select data-role="${esc(role)}">${opts}</select>
          <div class="profile-row">
            <select data-prof-model="${esc(role)}" title="调用模型">${mOpts}</select>
            <select data-prof-effort="${esc(role)}" title="思考强度">${eOpts}</select>
          </div>
        </div>
      </div>`;
    }).join("");
    $("route-controls").querySelectorAll("select[data-role]").forEach((sel) => {
      sel.addEventListener("change", async () => {
        await mutate({ action: "force_route", role: sel.dataset.role, slot_id: sel.value || null });
      });
    });
    $("route-controls").querySelectorAll("select[data-prof-model]").forEach((sel) => {
      sel.addEventListener("change", async () => {
        const role = sel.dataset.profModel;
        const eff = $("route-controls").querySelector(`select[data-prof-effort="${role}"]`)?.value || "high";
        await mutate({ action: "set_profile", role, model: sel.value, effort: eff });
      });
    });
    $("route-controls").querySelectorAll("select[data-prof-effort]").forEach((sel) => {
      sel.addEventListener("change", async () => {
        const role = sel.dataset.profEffort;
        const mod = $("route-controls").querySelector(`select[data-prof-model="${role}"]`)?.value || "";
        await mutate({ action: "set_profile", role, model: mod, effort: sel.value });
      });
    });
  }

  function renderEvents() {
    const evs = DATA.events || [];
    $("coverage").textContent = DATA.coverage ? `统计起点 ${new Date(DATA.coverage * 1000).toLocaleDateString("zh-CN")}` : "";
    if (!evs.length) {
      $("failover-events").innerHTML = `<div class="muted pad-empty">暂无切流或手动维护记录，当前均在主路运行。</div>`;
      return;
    }
    $("failover-events").innerHTML = evs.map((e) =>
      `<div class="event-item ${esc(e.kind)}"><span class="ev-dot"></span><span class="ev-time">${fmtTime(e.at)}</span><span>${esc(e.message)}</span></div>`
    ).join("");
  }

  function renderTasks() {
    const rows = (DATA.tasks || []).filter((t) => {
      if (TASK_FILTER === "all") return true;
      if (TASK_FILTER === "relevant") return !(t.state === "blocked" && t.block_kind === "ai_blocked");
      if (TASK_FILTER === "owner_decision") return t.state === "blocked" && t.block_kind === "owner_decision";
      if (TASK_FILTER === "ai_blocked") return t.state === "blocked" && t.block_kind === "ai_blocked";
      return t.state === TASK_FILTER;
    }).slice(0, 30);
    if (!rows.length) {
      $("tasks").innerHTML = `<div class="muted pad-empty">当前筛选下无任务。</div>`;
      return;
    }
    $("tasks").innerHTML = rows.map((t) => {
      const models = (t.logged_models && t.logged_models.length ? t.logged_models : (t.models || []).map((m) => m.model)).filter(Boolean).join(", ");
      const pr = t.pr ? ` · <a href="${esc(t.pr)}" target="_blank" rel="noopener">PR ↗</a>` : "";
      const pillCls = t.state === "blocked" ? (t.block_kind || "ai_blocked") : t.state;
      const pillTxt = t.state === "blocked"
        ? (t.block_kind === "owner_decision" ? "需你拍板" : "AI 待处理")
        : (STATE_LABELS[t.state] || t.state);
      return `
        <div class="task-row">
          <div class="task-row-top">
            <span class="task-row-id">${esc(t.id)}</span>
            <span class="status-pill ${esc(pillCls)}">${esc(pillTxt)}</span>
          </div>
          <div class="task-row-title">${esc(t.title)}${pr}</div>
          <div class="muted">${esc(t.repo || "")}${models ? " · " + esc(models) : ""}${t.diagnosis ? " · " + esc(t.diagnosis) : ""}</div>
        </div>`;
    }).join("");
  }

  function initSidebarControls() {
    if (localStorage.getItem("autoloop.sidebar") === "collapsed") {
      document.body.classList.add("sidebar-collapsed");
    }
    const btn = $("toggle-sidebar");
    if (btn) {
      btn.addEventListener("click", () => {
        document.body.classList.toggle("sidebar-collapsed");
        localStorage.setItem("autoloop.sidebar", document.body.classList.contains("sidebar-collapsed") ? "collapsed" : "open");
      });
    }
    document.querySelectorAll(".nav-section-head").forEach((h) => {
      h.addEventListener("click", () => h.closest(".nav-section")?.classList.toggle("is-collapsed"));
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    initSidebarControls();
    $("reload").addEventListener("click", load);
    $("task-filter").addEventListener("change", (e) => { TASK_FILTER = e.target.value; renderTasks(); });
    $("period-switch").querySelectorAll("button").forEach((b) => {
      b.addEventListener("click", () => {
        PERIOD = b.dataset.period;
        $("period-switch").querySelectorAll("button").forEach((x) => x.classList.toggle("active", x === b));
        render();
      });
    });
    load();
    setInterval(load, 15000);
  });
})();
