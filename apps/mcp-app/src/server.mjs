import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import {
  CallToolRequestSchema,
  ListResourcesRequestSchema,
  ListToolsRequestSchema,
  ReadResourceRequestSchema,
} from "@modelcontextprotocol/sdk/types.js";
import { execFile } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const HTML_PATH = path.resolve(__dirname, "../dist/topology.html");
const BASE_URL = (process.env.AUTOLOOP_DASHBOARD_URL || "http://127.0.0.1:13351").replace(/\/$/, "");
const APP_URI = "ui://autoloop/topology.html";
const HOME = os.homedir();
const PATH_ENV = {
  ...process.env,
  PATH: `/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${process.env.PATH || ""}`,
};

let cachedCsrf = "";

async function getJson(apiPath, timeoutMs = 10000) {
  const res = await fetch(`${BASE_URL}${apiPath}`, { signal: AbortSignal.timeout(timeoutMs) });
  if (!res.ok) throw new Error(`${apiPath} HTTP ${res.status}`);
  return await res.json();
}

async function postJson(apiPath, payload, timeoutMs = 15000) {
  if (!cachedCsrf) {
    cachedCsrf = (await getJson("/api/session", 5000)).csrf || "";
  }
  const send = () =>
    fetch(`${BASE_URL}${apiPath}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Origin: BASE_URL, "X-CSRF-Token": cachedCsrf },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(timeoutMs),
    });
  let res = await send();
  if (res.status === 403) {
    cachedCsrf = (await getJson("/api/session", 5000)).csrf || "";
    res = await send();
  }
  if (!res.ok) throw new Error(`${apiPath} HTTP ${res.status}`);
  return await res.json();
}

async function fetchAll() {
  try {
    const [topology, roadmap, state] = await Promise.all([
      getJson("/api/topology"),
      getJson("/api/roadmap").catch(() => null),
      getJson("/api/state").catch(() => null),
    ]);
    return { topology, roadmap, state, hubError: null };
  } catch (err) {
    return { topology: null, roadmap: null, state: null, hubError: err.message || String(err) };
  }
}

async function runCmd(bin, args, timeoutMs = 10000) {
  const { stdout } = await execFileAsync(bin, args, {
    timeout: timeoutMs,
    maxBuffer: 4 * 1024 * 1024,
    env: PATH_ENV,
  });
  return stdout;
}

async function ghJson(endpoint, timeoutMs = 9000) {
  const raw = await runCmd("gh", ["api", endpoint], timeoutMs);
  return JSON.parse(raw);
}

function resolveGithubRepos() {
  if (process.env.AUTOLOOP_GITHUB_REPOS) {
    return process.env.AUTOLOOP_GITHUB_REPOS.split(",").map((s) => s.trim()).filter(Boolean);
  }
  const cfgPath = path.join(HOME, ".agent-autoloop/hub-config.json");
  try {
    const cfg = JSON.parse(fs.readFileSync(cfgPath, "utf8"));
    const keys = Object.keys(cfg.repos || {}).filter((k) => k.includes("/") && !k.includes("<your-"));
    if (keys.length) return keys;
  } catch {}
  return [];
}

function readSyncFile(rel) {
  const full = path.join(HOME, "SyncBox", rel);
  try {
    const st = fs.statSync(full);
    const text = fs.readFileSync(full, "utf8");
    return {
      exists: true,
      path: full,
      size: st.size,
      mtime: Math.floor(st.mtimeMs / 1000),
      preview: text.slice(0, 1800),
    };
  } catch {
    return { exists: false, path: full, size: 0, mtime: 0, preview: "" };
  }
}

async function fetchPrChecks(repo, sha) {
  try {
    const [runsRes, statusRes] = await Promise.all([
      ghJson(`repos/${repo}/commits/${sha}/check-runs?per_page=30`, 6000).catch(() => ({ check_runs: [] })),
      ghJson(`repos/${repo}/commits/${sha}/status`, 6000).catch(() => ({ statuses: [] })),
    ]);
    const items = [];
    for (const cr of runsRes.check_runs || []) {
      const st = cr.status !== "completed" ? "pending" : ["success", "neutral", "skipped"].includes(cr.conclusion) ? "pass" : "fail";
      items.push({ name: cr.name, state: st });
    }
    const seen = new Set();
    for (const s of statusRes.statuses || []) {
      if (seen.has(s.context)) continue;
      seen.add(s.context);
      const st = s.state === "success" ? "pass" : s.state === "pending" ? "pending" : "fail";
      items.push({ name: s.context, state: st });
    }
    return {
      total: items.length,
      pass: items.filter((i) => i.state === "pass").length,
      fail: items.filter((i) => i.state === "fail").length,
      pending: items.filter((i) => i.state === "pending").length,
      items: items.slice(0, 12),
    };
  } catch {
    return { total: 0, pass: 0, fail: 0, pending: 0, items: [] };
  }
}

async function fetchRepoLive(repo) {
  try {
    const [openPrsRaw, closedPrsRaw, mainCommitsRaw, issuesRaw] = await Promise.all([
      ghJson(`repos/${repo}/pulls?state=open&sort=updated&direction=desc&per_page=8`),
      ghJson(`repos/${repo}/pulls?state=closed&sort=updated&direction=desc&per_page=6`),
      ghJson(`repos/${repo}/commits?sha=main&per_page=3`).catch(() => []),
      ghJson(`repos/${repo}/issues?labels=agent-handoff&state=open&per_page=5`),
    ]);

    const openPrs = await Promise.all(
      (openPrsRaw || []).map(async (pr) => ({
        number: pr.number,
        title: pr.title,
        url: pr.html_url,
        draft: !!pr.draft,
        author: pr.user?.login || "",
        branch: pr.head?.ref || "",
        sha: (pr.head?.sha || "").slice(0, 7),
        updatedAt: pr.updated_at,
        labels: (pr.labels || []).map((l) => l.name),
        checks: await fetchPrChecks(repo, pr.head?.sha || ""),
      }))
    );

    const recentMerged = (closedPrsRaw || [])
      .filter((pr) => pr.merged_at)
      .slice(0, 4)
      .map((pr) => ({
        number: pr.number,
        title: pr.title,
        url: pr.html_url,
        mergedAt: pr.merged_at,
        sha: (pr.merge_commit_sha || "").slice(0, 7),
        author: pr.user?.login || "",
      }));

    const mainHead = (mainCommitsRaw || [])[0]
      ? {
          sha: mainCommitsRaw[0].sha.slice(0, 7),
          message: (mainCommitsRaw[0].commit?.message || "").split("\n")[0],
          date: mainCommitsRaw[0].commit?.committer?.date || "",
          url: mainCommitsRaw[0].html_url,
        }
      : null;

    const handoffIssues = (issuesRaw || []).filter((i) => !i.pull_request);
    let issue = null;
    let comments = [];
    if (handoffIssues.length) {
      const top = handoffIssues[0];
      const allComments = await ghJson(`repos/${repo}/issues/${top.number}/comments?per_page=30`).catch(() => []);
      issue = {
        number: top.number,
        title: top.title,
        url: top.html_url,
        updatedAt: top.updated_at,
        totalComments: allComments.length,
      };
      comments = allComments
        .slice(-6)
        .reverse()
        .map((c) => ({
          id: c.id,
          author: c.user?.login || "unknown",
          createdAt: c.created_at,
          url: c.html_url,
          body: (c.body || "").slice(0, 1200),
        }));
    }

    return { repo, mainHead, openPrs, recentMerged, issue, comments, error: null };
  } catch (err) {
    return {
      repo,
      mainHead: null,
      openPrs: [],
      recentMerged: [],
      issue: null,
      comments: [],
      error: (err.stderr || err.message || "gh error").trim().slice(0, 140),
    };
  }
}

async function fetchGithubLive() {
  const repos = resolveGithubRepos();
  const boards = await Promise.all(repos.map(fetchRepoLive));
  const syncbox = {
    brief: readSyncFile("inbox/claude-brief.md"),
    reply: readSyncFile("inbox/claude-reply.md"),
  };
  return { now: Math.floor(Date.now() / 1000), boards, syncbox };
}

function fetchExperiments() {
  const expPath = process.env.AUTOLOOP_EXPERIMENTS_FILE || path.join(HOME, ".agent-autoloop/experiments.json");
  try {
    const parsed = JSON.parse(fs.readFileSync(expPath, "utf8"));
    return { now: Math.floor(Date.now() / 1000), projects: parsed.projects || [], source: expPath };
  } catch {
    return { now: Math.floor(Date.now() / 1000), projects: [], source: expPath };
  }
}

function summarize(bundle) {
  if (bundle.hubError) return `Autoloop hub offline (${bundle.hubError}); GitHub Live & Experiments tabs remain available.`;
  const topo = bundle.topology || {};
  const routes = Object.entries(topo.routes || {})
    .map(([role, r]) => `${role}→${r.selected || "none"}${r.is_failover ? "(failover)" : ""}`)
    .join(", ");
  return `Autoloop v3.2 loaded. Routes: ${routes}.`;
}

const server = new Server(
  { name: "autoloop-monitor", version: "3.2.0" },
  { capabilities: { tools: {}, resources: {} } }
);

server.setRequestHandler(ListResourcesRequestSchema, async () => ({
  resources: [
    {
      uri: APP_URI,
      name: "Autoloop",
      mimeType: "text/html;profile=mcp-app",
      _meta: { ui: { prefersBorder: false } },
    },
  ],
}));

server.setRequestHandler(ReadResourceRequestSchema, async (req) => {
  if (req.params.uri !== APP_URI) throw new Error(`Unknown resource: ${req.params.uri}`);
  return {
    contents: [
      {
        uri: APP_URI,
        mimeType: "text/html;profile=mcp-app",
        text: fs.readFileSync(HTML_PATH, "utf8"),
        _meta: { ui: { prefersBorder: false } },
      },
    ],
  };
});

server.setRequestHandler(ListToolsRequestSchema, async () => ({
  tools: [
    {
      name: "open_autoloop_topology",
      title: "Autoloop",
      description: "Open Autoloop v3.2 console (Overview & Roadmap, Topology, Tasks, Feishu Cards & Auto-Analysis, GitHub PR Live & Handoff Board, Experiments).",
      inputSchema: {
        type: "object",
        properties: {
          tab: {
            type: "string",
            enum: ["overview", "topology", "tasks", "feishu", "github", "experiments"],
            description: "Initial tab",
          },
          project: { type: "string", description: "Initial project id" },
        },
      },
      _meta: {
        ui: { resourceUri: APP_URI },
        "com.google.antigravity/ui": {
          entrypoints: [
            { type: "aux_pane", title: "Autoloop" },
            { type: "global", title: "Autoloop" },
          ],
        },
      },
    },
    {
      name: "get_autoloop_all",
      title: "Refresh Autoloop console",
      description: "App-only tool fetching overview, roadmap, topology, tasks, and Feishu cards.",
      inputSchema: { type: "object", properties: {} },
      _meta: { ui: { visibility: ["app"] } },
    },
    {
      name: "get_github_live",
      title: "Fetch GitHub PR progress, main HEAD, agent-handoff Issues & SyncBox relay",
      description: "App-only tool loading live PRs, CI checks, recent merges, agent-handoff Issues, and SyncBox inbox.",
      inputSchema: { type: "object", properties: {} },
      _meta: { ui: { visibility: ["app"] } },
    },
    {
      name: "get_experiments",
      title: "Fetch experiment & ablation metrics",
      description: "App-only tool reading structured experiment metrics JSON.",
      inputSchema: { type: "object", properties: {} },
      _meta: { ui: { visibility: ["app"] } },
    },
    {
      name: "mutate_topology",
      title: "Mutate topology route, model/effort, or maintenance",
      description: "App-only tool for /api/topology POST actions.",
      inputSchema: {
        type: "object",
        properties: {
          action: { type: "string", enum: ["toggle_maintenance", "clear_cooldown", "force_route", "set_profile"] },
          slot_id: { type: ["string", "null"] },
          enabled: { type: "boolean" },
          role: { type: "string" },
          model: { type: "string" },
          effort: { type: "string" },
        },
        required: ["action"],
      },
      _meta: { ui: { visibility: ["app"] } },
    },
    {
      name: "mutate_roadmap",
      title: "Toggle roadmap milestone",
      description: "App-only tool for /api/roadmap POST actions.",
      inputSchema: {
        type: "object",
        properties: { action: { type: "string" }, id: { type: "string" } },
        required: ["action"],
      },
      _meta: { ui: { visibility: ["app"] } },
    },
    {
      name: "mutate_task",
      title: "Mutate task state",
      description: "App-only tool for /api/tasks POST actions (retry, accept, cancel).",
      inputSchema: {
        type: "object",
        properties: {
          action: { type: "string", enum: ["retry", "accept", "cancel"] },
          id: { type: "string" },
        },
        required: ["action", "id"],
      },
      _meta: { ui: { visibility: ["app"] } },
    },
  ],
}));

server.setRequestHandler(CallToolRequestSchema, async (req) => {
  const { name, arguments: args = {} } = req.params;
  try {
    if (name === "open_autoloop_topology" || name === "get_autoloop_all") {
      const bundle = await fetchAll();
      return {
        content: [{ type: "text", text: summarize(bundle) }],
        structuredContent: {
          ...bundle,
          initialTab: args.tab || "overview",
          initialProject: args.project || "",
        },
      };
    }
    if (name === "get_github_live") {
      const github = await fetchGithubLive();
      const openCnt = github.boards.reduce((acc, b) => acc + (b.openPrs?.length || 0), 0);
      return {
        content: [{ type: "text", text: `GitHub live loaded: ${github.boards.length} repos, ${openCnt} open PRs` }],
        structuredContent: { github },
      };
    }
    if (name === "get_experiments") {
      const experiments = fetchExperiments();
      return {
        content: [{ type: "text", text: `Experiments loaded: ${experiments.projects.length} projects` }],
        structuredContent: { experiments },
      };
    }
    if (name === "mutate_topology") {
      const topology = await postJson("/api/topology", args);
      return { content: [{ type: "text", text: summarize({ topology }) }], structuredContent: { topology } };
    }
    if (name === "mutate_roadmap") {
      const roadmap = await postJson("/api/roadmap", args);
      return { content: [{ type: "text", text: "Roadmap updated." }], structuredContent: { roadmap } };
    }
    if (name === "mutate_task") {
      await postJson("/api/tasks", args);
      const bundle = await fetchAll();
      return { content: [{ type: "text", text: `Task ${args.id} -> ${args.action}` }], structuredContent: bundle };
    }
    throw new Error(`Unknown tool: ${name}`);
  } catch (err) {
    return {
      isError: true,
      content: [{ type: "text", text: `Autoloop error (${BASE_URL}): ${err.message}` }],
      structuredContent: { error: err.message },
    };
  }
});

await server.connect(new StdioServerTransport());
