import { build } from "esbuild";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const res = await build({
  entryPoints: [path.join(__dirname, "src/app.js")],
  bundle: true,
  minify: true,
  format: "esm",
  write: false,
});

const js = res.outputFiles[0].text.replace(/<\/script>/gi, "<\\/script>");
const html = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Autoloop</title>
<style>
:root {
  --bg: var(--color-background-primary, #ffffff);
  --bg2: var(--color-background-secondary, #f8fafc);
  --fg: var(--color-text-primary, #0f172a);
  --fg2: var(--color-text-secondary, #64748b);
  --bd: var(--color-border-primary, #dbe4f0);
}
* { box-sizing: border-box; }
body { margin: 0; padding: 12px 14px 24px; background: var(--bg); color: var(--fg); font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif); font-size: 13px; }
.nav { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; padding-bottom: 10px; margin-bottom: 12px; border-bottom: 1px solid var(--bd); }
.tabs { display: flex; gap: 5px; flex-wrap: wrap; }
.ctrls { display: flex; align-items: center; gap: 6px; }
.btn { border: 1px solid var(--bd); background: var(--bg2); color: var(--fg); border-radius: 8px; padding: 4px 10px; font-size: 12px; font-weight: 600; cursor: pointer; }
.btn.on { background: #2563eb; color: #fff; border-color: #2563eb; }
.btn.warn { border-color: #f97316; color: #ea580c; }
.kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(135px, 1fr)); gap: 8px; margin-bottom: 12px; }
.kpi { border: 1px solid var(--bd); border-radius: 11px; padding: 10px 12px; background: var(--bg2); display: flex; flex-direction: column; gap: 2px; }
.kpi.warn { border-color: #ef4444; }
.k-lbl { font-size: 11px; color: var(--fg2); }
.k-val { font-size: 21px; line-height: 1.2; }
.card { border: 1px solid var(--bd); border-radius: 12px; padding: 12px; background: var(--bg2); margin-bottom: 12px; }
.chead { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; }
.pills { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.pill { padding: 4px 9px; border-radius: 8px; background: var(--bg); border: 1px solid var(--bd); font-size: 11.5px; }
.pill.fo { border-color: #f97316; color: #ea580c; }
.rm-group { margin-top: 8px; }
.rm-gtitle { font-size: 12px; font-weight: 700; color: #2563eb; margin-bottom: 4px; }
.rm-item { display: flex; align-items: center; gap: 8px; padding: 5px 6px; border-radius: 7px; cursor: pointer; }
.rm-item:hover { background: var(--bg); }
.rm-item.done span:first-of-type { text-decoration: line-through; color: var(--fg2); }
.rm-tag { margin-left: auto; font-size: 10.5px; padding: 1px 7px; border-radius: 99px; background: var(--bg); border: 1px solid var(--bd); color: var(--fg2); }
.machines { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 10px; margin-bottom: 12px; }
.mcard { border: 1px solid var(--bd); border-radius: 11px; padding: 10px; background: var(--bg2); display: flex; flex-direction: column; gap: 7px; }
.mcard.acc-blue { border-top: 3px solid #3b82f6; } .mcard.acc-purple { border-top: 3px solid #8b5cf6; } .mcard.acc-emerald { border-top: 3px solid #10b981; }
.mhead { display: flex; justify-content: space-between; align-items: center; font-size: 13px; }
.badge { font-size: 10.5px; color: var(--fg2); }
.slots { display: flex; flex-direction: column; gap: 6px; }
.slot { background: var(--bg); border: 1px solid var(--bd); border-radius: 8px; padding: 7px 9px; display: flex; flex-direction: column; gap: 4px; }
.slot.act { border-color: #3b82f6; } .slot.act-fo { border-color: #f97316; } .slot.st-maintenance, .slot.st-cooldown { opacity: 0.68; }
.slot-h, .slot-m { display: flex; justify-content: space-between; align-items: center; gap: 6px; }
.slot-m { font-size: 11px; color: var(--fg2); }
.dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; margin-right: 4px; }
.dot.healthy { background: #10b981; } .dot.degraded { background: #f59e0b; } .dot.cooldown { background: #ef4444; } .dot.maintenance, .dot.offline { background: #94a3b8; }
.bar { height: 5px; background: var(--bd); border-radius: 99px; overflow: hidden; }
.fill { height: 100%; background: linear-gradient(90deg, #3b82f6, #10b981); } .fill.hi { background: linear-gradient(90deg, #f59e0b, #ef4444); }
.ptabs { display: flex; gap: 5px; flex-wrap: wrap; }
.ptab { border: 1px solid var(--bd); background: var(--bg); color: var(--fg); border-radius: 99px; padding: 3px 10px; font-size: 11.5px; font-weight: 600; cursor: pointer; }
.ptab.on { background: #1e293b; color: #fff; border-color: #1e293b; }
.svgwrap { overflow-x: auto; }
svg { width: 100%; min-width: 700px; height: auto; display: block; }
@keyframes fd { to { stroke-dashoffset: -32; } }
@keyframes pr { 0%,100% { stroke-opacity: .85; stroke-width: 2; } 50% { stroke-opacity: .25; stroke-width: 6; } }
.dash-ok { stroke-dasharray: 9 7; animation: fd .9s linear infinite; }
.dash-fo { stroke-dasharray: 7 5; animation: fd .65s linear infinite; }
.pulse { animation: pr 1.8s ease-in-out infinite; }
.rctrls { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 8px; margin-top: 10px; }
.rctrl { background: var(--bg); border: 1px solid var(--bd); border-radius: 9px; padding: 8px; display: flex; flex-direction: column; gap: 5px; font-size: 12px; }
.rctrl select { border: 1px solid var(--bd); background: var(--bg2); color: var(--fg); border-radius: 6px; padding: 4px 6px; font-size: 11.5px; }
.prow { display: grid; grid-template-columns: 1.3fr 1fr; gap: 5px; }
.trow { background: var(--bg); border: 1px solid var(--bd); border-radius: 9px; padding: 8px 10px; margin-bottom: 7px; display: flex; flex-direction: column; gap: 4px; }
.trow.hi-row { border-left: 3px solid #10b981; }
.trow.hi-warn { border-left: 3px solid #ef4444; }
.diag-box { margin-top: 3px; padding: 6px 8px; border-radius: 7px; background: rgba(37, 99, 235, 0.08); border: 1px solid rgba(37, 99, 235, 0.2); font-size: 11.5px; line-height: 1.45; }
.trow-h { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.tag { display: inline-block; padding: 1px 7px; border-radius: 99px; font-size: 10.5px; font-weight: 700; background: #dbeafe; color: #1d4ed8; }
.tag.owner_decision { background: #fee2e2; color: #b91c1c; }
.tag.ai_blocked { background: #e2e8f0; color: #475569; }
.tag.done { background: #d1fae5; color: #047857; }
.tag.review { background: #ede9fe; color: #6d28d9; }
.pre { margin: 4px 0 0; padding: 8px; background: var(--bg2); border: 1px solid var(--bd); border-radius: 7px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; white-space: pre-wrap; word-break: break-word; max-height: 220px; overflow-y: auto; }
.muted { color: var(--fg2); font-size: 11.5px; }
.err { background: #fee2e2; color: #991b1b; padding: 8px 10px; border-radius: 8px; margin-bottom: 10px; font-size: 12px; }
</style>
</head>
<body>
  <div class="nav">
    <div class="tabs">
      <button class="btn on" data-tab="overview">总览 &amp; 路线图</button>
      <button class="btn" data-tab="topology">三机拓扑</button>
      <button class="btn" data-tab="tasks">任务台账</button>
      <button class="btn" data-tab="feishu">飞书卡片 &amp; 分析</button>
      <button class="btn" data-tab="github">GitHub 实况 &amp; 交接</button>
      <button class="btn" data-tab="experiments">实验 &amp; 消融</button>
    </div>
    <div class="ctrls">
      <span class="rm-tag">v3.2</span>
      <span class="muted" id="status">加载中</span>
      <button class="btn" id="reload">↻</button>
    </div>
  </div>
  <div id="err" class="err" hidden></div>

  <section id="view-overview"></section>

  <section id="view-topology" hidden>
    <div class="chead">
      <b>三台机器 · AI 账号与用量</b>
      <div class="ctrls"><button class="btn on" data-per="today">今日</button><button class="btn" data-per="week">7天</button></div>
    </div>
    <div id="machines" class="machines"></div>
    <div class="card">
      <div class="chead"><b>三模型协作动态流水线</b><div id="ptabs" class="ptabs"></div></div>
      <div class="svgwrap"><svg id="flow" viewBox="0 0 1084 268"></svg></div>
      <div id="taskbox" style="margin-top:8px"></div>
    </div>
    <div class="card">
      <b>路由策略 · 调用模型与思考强度</b>
      <div id="rctrls" class="rctrls"></div>
    </div>
  </section>

  <section id="view-tasks" hidden>
    <div class="card">
      <div class="chead">
        <b>任务台账明细</b>
        <select id="tfilter" class="btn">
          <option value="relevant">精简视图（隐藏 AI 待处理）</option>
          <option value="owner_decision">🔴 仅需你拍板</option>
          <option value="running">执行中</option>
          <option value="review">待验收</option>
          <option value="ready">排队中</option>
          <option value="ai_blocked">🤖 AI 待处理/仲裁</option>
          <option value="done">已完成</option>
          <option value="all">全部任务</option>
        </select>
      </div>
      <div id="tlist"></div>
    </div>
  </section>

  <section id="view-feishu" hidden></section>
  <section id="view-github" hidden></section>
  <section id="view-experiments" hidden></section>

  <script type="module">${js}</script>
</body>
</html>`;

fs.mkdirSync(path.join(__dirname, "dist"), { recursive: true });
fs.writeFileSync(path.join(__dirname, "dist/topology.html"), html, "utf8");
console.log("BUILT dist/topology.html:", html.length, "bytes");
