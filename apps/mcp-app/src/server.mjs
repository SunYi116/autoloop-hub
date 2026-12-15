import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import {
  CallToolRequestSchema,
  ListResourcesRequestSchema,
  ListToolsRequestSchema,
  ReadResourceRequestSchema,
} from "@modelcontextprotocol/sdk/types.js";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const HTML_PATH = path.resolve(__dirname, "../dist/topology.html");
const BASE_URL = (process.env.AUTOLOOP_DASHBOARD_URL || "http://127.0.0.1:13351").replace(/\/$/, "");
const APP_URI = "ui://autoloop/topology.html";

let cachedCsrf = "";

async function getJson(apiPath, timeoutMs = 15000) {
  const res = await fetch(`${BASE_URL}${apiPath}`, { signal: AbortSignal.timeout(timeoutMs) });
  if (!res.ok) throw new Error(`${apiPath} HTTP ${res.status}`);
  return await res.json();
}

async function postJson(apiPath, payload, timeoutMs = 15000) {
  if (!cachedCsrf) {
    cachedCsrf = (await getJson("/api/session", 5000)).csrf || "";
  }
  const send = () => fetch(`${BASE_URL}${apiPath}`, {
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
  const [topology, roadmap, state] = await Promise.all([
    getJson("/api/topology"),
    getJson("/api/roadmap").catch(() => null),
    getJson("/api/state").catch(() => null),
  ]);
  return { topology, roadmap, state };
}

function summarize(bundle) {
  const topo = bundle.topology || {};
  const routes = Object.entries(topo.routes || {})
    .map(([role, r]) => `${role}→${r.selected || "none"}${r.is_failover ? "(failover)" : ""}`)
    .join(", ");
  const rm = bundle.roadmap;
  let rmStr = "";
  if (rm?.groups) {
    const items = rm.groups.flatMap((g) => g.items || []);
    const done = items.filter((i) => i.done).length;
    rmStr = ` Roadmap: ${done}/${items.length}.`;
  }
  return `Autoloop loaded.${rmStr} Routes: ${routes}.`;
}

const server = new Server(
  { name: "autoloop-monitor", version: "2.0.0" },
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
      description: "打开完整 Autoloop 控制台（运行总览 & 路线图、三机 AI 拓扑与协作流、任务台账）。",
      inputSchema: {
        type: "object",
        properties: {
          tab: { type: "string", enum: ["overview", "topology", "tasks"], description: "Initial tab" },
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
      description: "App-only tool fetching overview, roadmap, 3-machine topology, and tasks.",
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
        properties: {
          action: { type: "string" },
          id: { type: "string" },
        },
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
        structuredContent: { ...bundle, initialTab: args.tab || "overview", initialProject: args.project || "fleet-vla" },
      };
    }
    if (name === "mutate_topology") {
      const topology = await postJson("/api/topology", args);
      return {
        content: [{ type: "text", text: summarize({ topology }) }],
        structuredContent: { topology },
      };
    }
    if (name === "mutate_roadmap") {
      const roadmap = await postJson("/api/roadmap", args);
      return {
        content: [{ type: "text", text: "Roadmap updated." }],
        structuredContent: { roadmap },
      };
    }
    if (name === "mutate_task") {
      await postJson("/api/tasks", args);
      const bundle = await fetchAll();
      return {
        content: [{ type: "text", text: `Task ${args.id} -> ${args.action}` }],
        structuredContent: bundle,
      };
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
