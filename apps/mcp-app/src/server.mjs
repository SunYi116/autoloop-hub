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

async function fetchTopology() {
  const res = await fetch(`${BASE_URL}/api/topology`, { signal: AbortSignal.timeout(15000) });
  if (!res.ok) throw new Error(`Dashboard HTTP ${res.status}`);
  return await res.json();
}

async function mutateTopology(payload) {
  if (!cachedCsrf) {
    const sr = await fetch(`${BASE_URL}/api/session`, { signal: AbortSignal.timeout(5000) });
    if (!sr.ok) throw new Error(`Session HTTP ${sr.status}`);
    const sj = await sr.json();
    cachedCsrf = sj.csrf || "";
  }
  const doPost = async () => fetch(`${BASE_URL}/api/topology`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Origin: BASE_URL,
      "X-CSRF-Token": cachedCsrf,
    },
    body: JSON.stringify(payload),
    signal: AbortSignal.timeout(15000),
  });
  let res = await doPost();
  if (res.status === 403) {
    cachedCsrf = "";
    const sr = await fetch(`${BASE_URL}/api/session`, { signal: AbortSignal.timeout(5000) });
    cachedCsrf = (await sr.json()).csrf || "";
    res = await doPost();
  }
  if (!res.ok) throw new Error(`Mutate HTTP ${res.status}`);
  return await res.json();
}

function summarize(data) {
  const routes = Object.entries(data.routes || {})
    .map(([role, r]) => `${role}→${r.selected || "none"}${r.is_failover ? "(failover)" : ""}`)
    .join(", ");
  const projs = (data.projects || [])
    .map((p) => `${p.id}: ${p.stage_label} [${p.active_slot || "-"}]`)
    .join(" | ");
  return `Autoloop 3-machine topology loaded. Routes: ${routes}. Projects: ${projs}`;
}

const server = new Server(
  { name: "autoloop-monitor", version: "1.0.0" },
  { capabilities: { tools: {}, resources: {} } }
);

server.setRequestHandler(ListResourcesRequestSchema, async () => ({
  resources: [
    {
      uri: APP_URI,
      name: "Autoloop 三机 AI 拓扑与三模型协作流",
      mimeType: "text/html;profile=mcp-app",
      _meta: { ui: { prefersBorder: false } },
    },
  ],
}));

server.setRequestHandler(ReadResourceRequestSchema, async (req) => {
  if (req.params.uri !== APP_URI) {
    throw new Error(`Unknown resource: ${req.params.uri}`);
  }
  const html = fs.readFileSync(HTML_PATH, "utf8");
  return {
    contents: [
      {
        uri: APP_URI,
        mimeType: "text/html;profile=mcp-app",
        text: html,
        _meta: { ui: { prefersBorder: false } },
      },
    ],
  };
});

server.setRequestHandler(ListToolsRequestSchema, async () => ({
  tools: [
    {
      name: "open_autoloop_topology",
      title: "Autoloop 三机拓扑",
      description: "打开三机 AI 拓扑、各账号实时用量与三模型协作动态流动图（支持侧边栏与全局视图）。",
      inputSchema: {
        type: "object",
        properties: {
          project: { type: "string", description: "Optional initial project id (fleet-vla, vla-adapter, autoloop-hub)" },
        },
      },
      _meta: {
        ui: { resourceUri: APP_URI },
        "com.google.antigravity/ui": {
          entrypoints: [
            { type: "aux_pane", title: "Autoloop 三机拓扑" },
            { type: "global", title: "Autoloop 三机拓扑" },
          ],
        },
      },
    },
    {
      name: "get_topology",
      title: "Refresh topology",
      description: "App-only tool to fetch live 3-machine AI topology snapshot.",
      inputSchema: { type: "object", properties: {} },
      _meta: { ui: { visibility: ["app"] } },
    },
    {
      name: "mutate_topology",
      title: "Mutate topology route or maintenance",
      description: "App-only tool to toggle slot maintenance, clear cooldown, or lock role route.",
      inputSchema: {
        type: "object",
        properties: {
          action: { type: "string", enum: ["toggle_maintenance", "clear_cooldown", "force_route"] },
          slot_id: { type: ["string", "null"] },
          enabled: { type: "boolean" },
          role: { type: "string" },
        },
        required: ["action"],
      },
      _meta: { ui: { visibility: ["app"] } },
    },
  ],
}));

server.setRequestHandler(CallToolRequestSchema, async (req) => {
  const { name, arguments: args = {} } = req.params;
  try {
    if (name === "open_autoloop_topology" || name === "get_topology") {
      const data = await fetchTopology();
      return {
        content: [{ type: "text", text: summarize(data) }],
        structuredContent: { topology: data, initialProject: args.project || "fleet-vla" },
      };
    }
    if (name === "mutate_topology") {
      const data = await mutateTopology(args);
      return {
        content: [{ type: "text", text: summarize(data) }],
        structuredContent: { topology: data },
      };
    }
    throw new Error(`Unknown tool: ${name}`);
  } catch (err) {
    return {
      isError: true,
      content: [{ type: "text", text: `Autoloop dashboard error (${BASE_URL}): ${err.message}` }],
      structuredContent: { error: err.message, baseUrl: BASE_URL },
    };
  }
});

const transport = new StdioServerTransport();
await server.connect(transport);
