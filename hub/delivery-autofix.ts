import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { createIO } from "../app/plugins/delivery/github.ts";
import { deliver, DeliveryRefusal, DeliverySuperseded, disableAuto, status, type DeliveryIO } from "../app/plugins/delivery/delivery.ts";
import { deliveryReceipt, question, receiptBlock, subjectNumber } from "../app/plugins/delivery/input.ts";
import { ledger } from "../app/plugins/delivery/review-ledger.ts";

export const KEPT_OVERRIDE_PREFIX = "不改，原因：";
const UNHANDLED_PREFIXES = ["审查清单第", "审查清单已出", "连续两轮审查"] as const;

const DEFAULT_FAST_LANE_PATHS = ["docs/**", "*.md", "tests/**", "hub/test_*.py", "configs/*.example.*", "skills/**"];
const DEFAULT_BLOCKED_PATHS = [".env", ".env.*", "**/.env", "**/.env.*", "*.pem", "*.key", "*.pt", "*.ckpt", "*.safetensors"];

function globMatches(filePath: string, pattern: string): boolean {
  const norm = filePath.replaceAll("\\", "/").replace(/^(?:\.\/)+/, "");
  const pat = pattern.replaceAll("\\", "/").replace(/^(?:\.\/)+/, "");
  const toRegex = (p: string) => {
    let re = "^";
    for (let i = 0; i < p.length; i++) {
      if (p[i] === "*" && p[i + 1] === "*") {
        if (p[i + 2] === "/") {
          re += "(?:.*/)?";
          i += 2;
        } else {
          re += ".*";
          i += 1;
        }
      } else if (p[i] === "*") {
        re += "[^/]*";
      } else if (p[i] === "?") {
        re += "[^/]";
      } else {
        re += p[i].replace(/[.+^${}()|[\]\\]/g, "\\$&");
      }
    }
    return new RegExp(re + "$");
  };
  if (toRegex(pat).test(norm)) return true;
  if (!pat.includes("/")) {
    const base = norm.split("/").pop() ?? norm;
    if (toRegex(pat).test(base)) return true;
  }
  return false;
}

export function isFastLaneFilesSafe(changedFiles: string[], policy: any): boolean {
  const fastCfg = policy?.fast_lane;
  if (!fastCfg?.enabled || !fastCfg?.skip_vm_gate) return false;
  if (!Array.isArray(changedFiles) || changedFiles.length === 0) return false;
  const maxFiles = typeof fastCfg.max_files === "number" ? fastCfg.max_files : 6;
  if (maxFiles <= 0 || changedFiles.length > maxFiles) return false;
  const strictPatterns: string[] = [
    ...DEFAULT_BLOCKED_PATHS,
    ...(Array.isArray(policy?.high_risk_paths) ? policy.high_risk_paths : []),
    ...(Array.isArray(policy?.blocked_paths) ? policy.blocked_paths : []),
    ...(Array.isArray(policy?.forbidden_files) ? policy.forbidden_files : []),
    ...Object.keys(policy?.pinned_files ?? {}),
  ];
  const allowedFast: string[] = Array.isArray(fastCfg.allowed_paths) && fastCfg.allowed_paths.length
    ? fastCfg.allowed_paths
    : DEFAULT_FAST_LANE_PATHS;
  for (const fp of changedFiles) {
    if (strictPatterns.some((pat) => globMatches(fp, pat))) return false;
    if (!allowedFast.some((pat) => globMatches(fp, pat))) return false;
  }
  return true;
}

export function isUnhandledChecklistRefusal(message: string): boolean {
  return UNHANDLED_PREFIXES.some((prefix) => message.startsWith(prefix));
}

export function formatKeptOverrideNote(label: string, head: string, detail?: string): string {
  const suffix = detail ? `：${detail}` : "";
  return `${KEPT_OVERRIDE_PREFIX}${label}（head ${head.slice(0, 12)}）${suffix}`;
}

function loadHubConfig(): any {
  const root = process.env.AUTOLOOP_HUB_HOME || join(homedir(), ".agent-autoloop");
  const cfgPath = join(root, "hub-config.json");
  if (existsSync(cfgPath)) {
    try { return JSON.parse(readFileSync(cfgPath, "utf8")); } catch {}
  }
  return {};
}
const hubCfg = loadHubConfig();
const repo: string = process.argv[2] || process.env.AUTOLOOP_DEFAULT_REPO || hubCfg.default_repo || "<your-github>/<your-repo>";
const repoOwner: string = process.env.AUTOLOOP_GITHUB_OWNER || hubCfg.owner || repo.split("/")[0] || "<your-github>";
const trustedOwnerId: number = Number(process.env.AUTOLOOP_OWNER_ID || hubCfg.owner_id || 0);
function resolveAttentionOnlyFeishu(envVal: unknown, cfg: any): boolean {
  const normalized = String(envVal ?? "").trim().toLowerCase();
  if (/^(?:1|true|yes)$/.test(normalized)) return true;
  if (/^(?:0|false|no)$/.test(normalized)) return false;
  return Boolean(cfg?.notifications?.attention_only);
}

const attentionOnlyFeishu: boolean = resolveAttentionOnlyFeishu(
  process.env.AUTOLOOP_ATTENTION_ONLY_FEISHU,
  hubCfg,
);
const repoPolicy: any = (hubCfg.repos && hubCfg.repos[repo]) || {};
const pythonCmd: string = process.env.AUTOLOOP_PYTHON || (process.platform === "win32" ? "python" : "python3");
type Context = Parameters<typeof subjectNumber>[1] & { answers?: unknown[] };
const has = (issue: any, label: string) => (issue.labels ?? []).some((item: any) => item.name === label);

class VmCpuFailure extends Error {
  readonly head: string;
  readonly run: string;

  constructor(head: string, run: string) {
    super("隔离 VM CPU 检查失败");
    this.head = head;
    this.run = run;
  }
}



function askGeminiArbiter(number: number, prTitle: string, head: string, items: { title: string; text: string }[]): { verdict: "OVERRIDE_OK" | "MUST_FIX" | "UNAVAILABLE"; reason: string } {
  const listText = items.map((i) => `- ${i.title}: ${i.text}`).join("\n");
  const prompt = [
    "你是跨模型 PR 交付仲裁员。该 PR 已经过两轮 Codex 独立审查且 CPU/隔离 VM 检查均已通过，目前仍残留以下审查条目：",
    `PR #${number}：${prTitle}`,
    `提交：${head.slice(0, 12)}`,
    listText || "（见 PR 正文 Codex 审查记录）",
    "",
    "请严格判断这些残留意见是否属于必须继续修复的真实阻断缺陷（有确定性代码路径或测试证实的数据泄漏、崩溃、口径错误、违反安全/红线合同），还是缺乏确定性触发证据的纯静态猜测/边缘细节/吹毛求疵（如标有 [未实跑推断] 或需极端多条件凑齐的假设，应倾向 OVERRIDE_OK）。",
    "请按标准 JSON 报告格式返回，report 第 1 行必须严格为 VERDICT: OVERRIDE_OK 或 VERDICT: MUST_FIX，第 2 行起用不超过 100 字中文说明理由。",
  ].join("\n");
  const py = [
    "import json, os, sys, tempfile",
    "from pathlib import Path",
    "root = Path(os.environ.get('AUTOLOOP_HUB_HOME') or (Path.home() / '.agent-autoloop'))",
    "sys.path.insert(0, str(root / 'bin'))",
    "import gemini_bridge",
    "data = gemini_bridge.plan(sys.argv[1], sys.argv[2], diagnostics=Path(tempfile.gettempdir()) / (sys.argv[1] + '.diag.json'), timeout=90)",
    "print(json.dumps(data, ensure_ascii=False))",
  ].join("; ");
  const res = spawnSync(pythonCmd, ["-c", py, `pr-${number}-arbiter`, prompt], {
    encoding: "utf8",
    timeout: 105_000,
    windowsHide: true,
    env: { ...process.env, PYTHONIOENCODING: "utf-8" },
  });
  if (res.status !== 0 || !res.stdout?.trim()) {
    return { verdict: "UNAVAILABLE", reason: (res.stderr || "gemini_bridge failed").trim().slice(0, 160) };
  }
  try {
    const parsed = JSON.parse(res.stdout.trim().split("\n").pop()!);
    const report = String(parsed?.report ?? "").trim();
    if (!report || parsed?.failure) return { verdict: "UNAVAILABLE", reason: String(parsed?.failure ?? "empty report") };
    const lines = report.split("\n").map((s: string) => s.trim()).filter(Boolean);
    const first = lines[0] ?? "";
    const reason = lines.slice(1).join(" ").slice(0, 140) || "Gemini 仲裁结论";
    const m = /^(?:VERDICT:\s*)?(OVERRIDE_OK|MUST_FIX)$/i.exec(first);
    if (m) {
      return { verdict: m[1].toUpperCase() as "OVERRIDE_OK" | "MUST_FIX", reason };
    }
    return { verdict: "UNAVAILABLE", reason: `未识别裁决：${first.slice(0, 60)}` };
  } catch (e) {
    return { verdict: "UNAVAILABLE", reason: String(e).slice(0, 120) };
  }
}

export function fillUnhandledLedger(body: string | null | undefined, reason: string): string {
  const normalized = (body ?? "").replaceAll("\r\n", "\n");
  const match = /^## Codex 审查\n([\s\S]*?)(?=^## |$(?![\s\S]))/m.exec(normalized);
  if (!match) return normalized;
  const cleanReason = reason.replace(/\s+/g, " ").trim();
  const updatedSection = match[0].replace(/^   处理：[ \t]*$/gm, `   处理：${cleanReason}`);
  return normalized.slice(0, match.index) + updatedSection + normalized.slice(match.index + match[0].length);
}

export function extractUnhandledTitles(body: string | null | undefined, limit = 5): { title: string; text: string }[] {
  const parsed = ledger(body);
  const pending = new Set(parsed.unhandled);
  const items: { title: string; text: string }[] = [];
  for (const line of parsed.record.split("\n")) {
    const m = /^(\d+)\. \*\*(.+)\*\*$/.exec(line.trim());
    if (m && pending.has(Number(m[1]))) {
      items.push({ title: `${m[1]}. ${m[2]}`, text: "请结合 PR 正文「Codex 审查」条目核实并修复或说明理由。" });
      if (items.length >= limit) break;
    }
  }
  return items;
}

function repair(number: number, pr: any, findings: { title: string; text: string }[], kind: string,
                head: string, vmRun?: string) {
  if (pr.head.sha !== head || pr.base.ref !== "main" || !has(pr, "deliver") || !has(pr, "autofix") ||
      pr.state !== "open" || pr.head.repo?.full_name !== repo || pr.user.login !== repoOwner) return null;
  const subject = `${repo}#${number}`;
  const detail = JSON.stringify({ repo, number, head, kind, findings, ...(vmRun ? { vmRun } : {}) });
  if (Buffer.byteLength(detail) > 16000) throw new Error("修复资料过长，需要本人缩小范围");
  return `PR #${number} 发现问题，已退回开发 Agent 自动修复\n` + receiptBlock({
    events: [{
      id: `autofix-${number}-${head}`, type: "delivery.repair", subject,
      summary: `PR #${number} 需要修复`, detail, link: `https://github.com/${repo}/pull/${number}`,
    }],
  });
}

/** Run the private project's unchanged repair authorization and VM gate on the upstream delivery engine. */
export async function runDelivery(context: Context, io: DeliveryIO) {
  const number = subjectNumber(repo, context);
  const rawApi = io.api;
  const merge = io.merge;
  const TRUSTED_OWNER_IDS = trustedOwnerId > 0 ? [trustedOwnerId] : [];
  // 高危路径从 ~/.agent-autoloop/hub-config.json 的 repos[repo].high_risk_paths 读取，升档 xhigh，普通文件默认 high
  const XHIGH_REDLINE_PATHS: string[] = Array.isArray(repoPolicy.high_risk_paths)
    ? repoPolicy.high_risk_paths
    : [];
  const withTrusted = (config: any) => {
    const rawReview = config?.review ?? {};
    const agents = Array.isArray(rawReview.agents)
      ? rawReview.agents.map((a: any) => ({ ...a, effort: "high" }))
      : rawReview.agents;
    return {
      ...config,
      review: {
        ...rawReview,
        ...(agents !== undefined ? { agents } : {}),
        xhigh: Array.from(new Set([...(rawReview.xhigh ?? []), ...XHIGH_REDLINE_PATHS])),
        trusted: Array.from(new Set([...(rawReview.trusted ?? []), ...TRUSTED_OWNER_IDS])),
      },
    };
  };
  const isFastLanePr = (prObj: any) => has(prObj, "fast-lane");
  const guarded: DeliveryIO = {
    ...io,
    attestReviewOnly: true,
    ...(io.review ? { review: ((...args: any[]) => (io.review as any)(...args.map((a) => (a && typeof a === "object" && "review" in a ? withTrusted(a) : a)))) as any } : {}),
    ...(io.verifyReview ? { verifyReview: ((...args: any[]) => (io.verifyReview as any)(...args.map((a) => (a && typeof a === "object" && "review" in a ? withTrusted(a) : a)))) as any } : {}),
  };
  let activeHead: string | undefined;
  let checkedHead: string | undefined;
  guarded.api = async (path, body, method) => {
    const checking = /^actions\/workflows\/[^/]+\/runs\?head_sha=([a-f0-9]{40})&/.exec(path);
    if (checking) checkedHead = checking[1];
    const marking = /^statuses\/([a-f0-9]{40})$/.exec(path);
    if (marking && body?.context === "delivery" && body?.state === "pending") activeHead = marking[1];
    return rawApi(path, body, method);
  };
  guarded.merge = async (pr, config) => {
    const head = pr.head.sha;
    for (;;) {
      const current = await rawApi(`pulls/${pr.number}`);
      if (current.merged_at) return;
      if (current.head.sha !== head || current.base.ref !== "main" || current.state !== "open" ||
          current.head.repo?.full_name !== repo) throw new Error("等待隔离 VM 检查时 PR 已变化");
      if (!has(current, "deliver") || has(current, "deliver-review"))
        throw new Error("等待隔离 VM 检查时交付标记已变化");
      if (isFastLanePr(current) && Boolean(repoPolicy.fast_lane?.enabled) && Boolean(repoPolicy.fast_lane?.skip_vm_gate)) {
        const prFiles = await rawApi(`pulls/${current.number}/files?per_page=100`);
        const fileList: string[] = [];
        if (Array.isArray(prFiles)) {
          for (const f of prFiles) {
            const name = String(f?.filename ?? "").trim();
            if (name) fileList.push(name);
            const prev = String(f?.previous_filename ?? "").trim();
            if (prev && prev !== name) fileList.push(prev);
          }
        }
        if (Array.isArray(prFiles) && prFiles.length > 0 && prFiles.length < 100 && isFastLaneFilesSafe(fileList, repoPolicy)) {
          return merge(current, config);
        }
      }
      const { statuses } = await rawApi(`commits/${head}/status?per_page=100`);
      const vm = statuses.find((item: any) => item.context === "isolated-vm-cpu");
      if (vm?.state === "success") return merge(current, config);
      if (vm?.state === "failure") {
        const run = /^CPU contracts failed in guest; (vm-[a-zA-Z0-9_-]+)$/.exec(vm.description ?? "")?.[1];
        if (run) throw new VmCpuFailure(head, run);
        throw new Error("隔离 VM 失败缺少可验证的检查回执，请重新运行检查");
      }
      if (vm?.state === "error") throw new Error("隔离 VM 基础设施错误，请先恢复检查环境");
      await guarded.wait();
    }
  };

  const issue = await guarded.api(`issues/${number}`);
  if (!issue.pull_request) {
    if (issue.state !== "open" || !has(issue, "ask-owner")) return "没有待处理的问题";
    if (context.answers?.length) {
      await guarded.api(`issues/${number}/labels/ask-owner`, undefined, "DELETE");
      return "已记录处理结果";
    }
    return "有一件事需要你处理\n" + receiptBlock({ ask: [question(issue)] });
  }
  try {
    const rawAnswers = (context.answers ?? []) as any[];
    const lastAnswer = rawAnswers.at(-1);
    if (lastAnswer) {
      let about: any = null;
      try { about = JSON.parse(lastAnswer.about || "{}"); } catch {}
      if (about && about.kind === "review-stalled" && about.repo === repo && about.number === number) {
        const currentPr = await guarded.api(`pulls/${number}`);
        if (currentPr.state !== "open" || currentPr.head.sha !== about.head) {
          return "本人决定对应的 PR 提交已变化或关闭，未应用旧决定。";
        }
        if (lastAnswer.choice === 2) {
          return "本人选择暂不处理，已保留当前 PR 审查记录，未放行或合并。";
        }
        if (lastAnswer.choice === 1) {
          const items = extractUnhandledTitles(currentPr.body, 10);
          const repaired = repair(
            number,
            currentPr,
            items.length ? items : [{ title: "按 PR 正文「Codex 审查」未处理高/中风险条目修复", text: "修复 PR 正文「Codex 审查」中未闭环的高/中风险（或旧版挡上线）问题。" }],
            "review",
            currentPr.head.sha,
          );
          return repaired ?? "当前 PR 未开启 autofix 授权标签，无法自动退回修复；请手动处理。";
        }
        if (lastAnswer.choice === 0) {
          const ownerNote = formatKeptOverrideNote("本人通过中台决定卡确认放行", currentPr.head.sha);
          const filledBody = fillUnhandledLedger(currentPr.body, ownerNote);
          if (filledBody !== (currentPr.body ?? "").replaceAll("\r\n", "\n")) {
            await guarded.api(`pulls/${number}`, { body: filledBody }, "PATCH");
          }
          await status(guarded, currentPr.head.sha, `delivery-owner/${number}`, "success", ownerNote);
        }
      }
    }
    const result = await deliver(repo, number, guarded);
    const pr = await guarded.api(`pulls/${number}`);
    if (result.findings?.length && result.head !== pr.head.sha)
      return "审查后 PR 已更新，旧结论未用于新提交；等待当前提交重新审查。";
    return (result.findings?.length && result.head &&
      repair(number, pr, result.findings, "review", result.head))
      || deliveryReceipt(number, result, has(issue, "deliver-attended") || attentionOnlyFeishu, repo);
  } catch (error) {
    if (error instanceof DeliverySuperseded) return error.message;
    const pr = await guarded.api(`pulls/${number}`);
    if (pr.auto_merge) await disableAuto(number, guarded);
    const message = (error as Error).message;
    const affected = error instanceof VmCpuFailure ? error.head
      : error instanceof DeliveryRefusal ? error.head ?? checkedHead ?? activeHead : checkedHead ?? activeHead;
    if (affected && affected === pr.head.sha) await status(guarded, affected, "delivery", "failure", message);

    if (error instanceof VmCpuFailure) {
      const output = repair(number, pr, [{
        title: "隔离 VM CPU 合同检查失败", text: "根据本提交的隔离 VM 检查日志修复。保留既有测试与合同。",
      }], "vm-cpu", error.head, error.run);
      if (output) return output;
    } else if (error instanceof DeliveryRefusal && isUnhandledChecklistRefusal(message)) {
      if (!affected || affected !== pr.head.sha) {
        return "审查拒绝后 PR 已更新为新提交，旧结论未触发仲裁或放行；等待当前提交重新审查。";
      }
      const items = extractUnhandledTitles(pr.body, 10);
      const rounds = ledger(pr.body).rounds.length;
      if (rounds <= 1 && !message.startsWith("连续两轮审查")) {
        const repaired = repair(
          number,
          pr,
          items.length ? items : [{ title: "按 PR 正文「Codex 审查」未处理高/中风险条目修复", text: "修复 PR 正文「Codex 审查」中未闭环的高/中风险问题。" }],
          "review",
          pr.head.sha,
        );
        if (repaired) return repaired;
      }
      // 超过首轮或未开启 autofix：自动请 Gemini 仲裁，减少不必要的死锁与人工打扰。
      const arb = askGeminiArbiter(number, pr.title ?? `PR #${number}`, pr.head.sha, items.slice(0, 5));
      if (arb.verdict === "OVERRIDE_OK") {
        const latestPr = await guarded.api(`pulls/${number}`);
        if (latestPr.head?.sha !== affected) {
          return "仲裁期间 PR 已更新为新提交，放弃放行旧裁决；等待新提交重新审查。";
        }
        const note = formatKeptOverrideNote("Gemini 仲裁放行", affected, arb.reason);
        const filledBody = fillUnhandledLedger(latestPr.body, note);
        if (filledBody !== (latestPr.body ?? "").replaceAll("\r\n", "\n")) {
          await guarded.api(`pulls/${number}`, { body: filledBody }, "PATCH");
        }
        await status(guarded, affected, `delivery-owner/${number}`, "success", note);
        try {
          const resumed = await deliver(repo, number, guarded);
          return `Gemini 仲裁无需继续审查，已自动放行推进合并：${arb.reason}\n` + deliveryReceipt(number, resumed, has(issue, "deliver-attended") || attentionOnlyFeishu, repo);
        } catch (resumeErr) {
          if (resumeErr instanceof DeliverySuperseded) return resumeErr.message;
          const postPr = await guarded.api(`pulls/${number}`);
          if (postPr.auto_merge) await disableAuto(number, guarded);
          const resumeMsg = (resumeErr as Error).message;
          const resumeHead = resumeErr instanceof VmCpuFailure ? resumeErr.head : postPr.head.sha;
          if (resumeHead && resumeHead === postPr.head.sha) {
            await status(guarded, resumeHead, "delivery", "failure", resumeMsg);
          }
          if (resumeErr instanceof VmCpuFailure) {
            const vmOut = repair(number, postPr, [{
              title: "隔离 VM CPU 合同检查失败", text: "根据本提交的隔离 VM 检查日志修复。保留既有测试与合同。",
            }], "vm-cpu", resumeErr.head, resumeErr.run);
            if (vmOut) return vmOut;
          }
          return `PR #${number} 仲裁放行后合并门禁受阻：${resumeMsg}`;
        }
      }
      if (arb.verdict === "MUST_FIX" && items.length) {
        const repaired = repair(number, pr, items, "review", pr.head.sha);
        if (repaired) return `Gemini 仲裁确有必要继续修复（${arb.reason}），已自动退回开发 Agent 续修。\n` + repaired;
      }
      const summaryLines = items.length
        ? "\n\n当前未闭环高/中风险项：\n" + items.map((item) => `- ${item.title}`).join("\n")
        : "";
      const cardText = `${message}\n\nhead: ${pr.head.sha.slice(0, 12)}\nGemini 仲裁状态：${arb.verdict} (${arb.reason})${summaryLines}`;
      return `PR #${number} 审查清单未闭环，交由本人拍板\n` + receiptBlock({
        ask: [{
          key: `delivery-stalled-${number}-${pr.head.sha.slice(0, 12)}`,
          title: `PR #${number} 审查清单未闭环，请你拍板`,
          text: cardText,
          options: [
            "人工放行（回填处理说明并写入 delivery-owner 状态）",
            "照审查意见退回自动修复",
            "暂不处理，保留现状",
          ],
          about: JSON.stringify({ kind: "review-stalled", repo, number, head: pr.head.sha }),
        }],
      });
    } else if (error instanceof DeliveryRefusal && message.startsWith("完整检查没有通过。")) {
      if (!checkedHead || checkedHead !== error.head || pr.head.sha !== checkedHead)
        return "检查后提交已变化，旧检查失败未用于当前提交。";
      const output = repair(number, pr, [{
        title: "CPU workflow 检查失败",
        text: "修复失败的 CPU 合同检查。由固定脚本另取失败日志；不得通过删除测试、放松合同或指标定义来通过。",
      }], "cpu", checkedHead);
      if (output) return output;
    }
    throw error;
  }
}

async function main() {
  const context = JSON.parse(readFileSync(process.env.AGENT_AUTOLOOP_CONTEXT!, "utf8"));
  const folder = mkdtempSync(join(tmpdir(), "autoloop-review-"));
  const io = createIO(repo, folder);
  // Use upstream v1.10.0 reviewDelivery (io.review + io.verifyReview):
  // tiered findings (高/中/低 risk checklist, backward-compatible with 挡上线/建议), incremental follow-up, 2-round cap + Gemini arbiter.
  try {
    console.log(await runDelivery(context, io));
  } finally {
    rmSync(folder, { recursive: true, force: true });
  }
}

if (import.meta.main) {
  try {
    await main();
  } catch (error) {
    console.error((error as Error).message);
    process.exitCode = 1;
  }
}
