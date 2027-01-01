#!/usr/bin/env python3
"""Idempotently patch bundled agent-autoloop delivery plugin for dynamic Codex model & provider resolution.

Supports two modes cleanly from `$AUTOLOOP_HUB_HOME/hub-config.json` (default `~/.agent-autoloop/hub-config.json`):
  1. Custom OpenAI-compatible gateway (`codex_provider` in `hub-config.json`):
     passes `-c model_provider=...` overrides into `codex exec --ignore-user-config` and resolves
     the model from `codex_provider.model` (ignoring expired ChatGPT-account caches).
  2. Standard ChatGPT-account Codex (no `codex_provider`):
     reads the live supported model catalog from `$CODEX_HOME/models_cache.json`
     (`visibility === "list"`, ordered by ascending `priority`), auto-migrates retired slugs,
     and retries once at runtime on `model is not supported` after Codex refreshes its cache.

Usage:
  python3 scripts/patch_delivery_dynamic_model.py [--delivery-dir ~/.agent-autoloop/app/plugins/delivery] [--check]
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import shutil
import sys

PATCH_MARKER = "codexProviderArgs"

POLICY_HELPER = '''import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export type HubCodexProvider = {
  name: string;
  display_name?: string;
  base_url: string;
  wire_api?: string;
  env_key?: string;
  model?: string;
};

export function loadHubCodexProvider(): HubCodexProvider | null {
  try {
    const root = process.env.AUTOLOOP_HUB_HOME || join(homedir(), ".agent-autoloop");
    const cfgPath = join(root, "hub-config.json");
    if (!existsSync(cfgPath)) return null;
    const raw = JSON.parse(readFileSync(cfgPath, "utf8"))?.codex_provider;
    if (raw && typeof raw === "object" && typeof raw.name === "string" && raw.name.trim() && typeof raw.base_url === "string" && raw.base_url.trim()) {
      return raw as HubCodexProvider;
    }
  } catch {}
  return null;
}

export function codexProviderArgs(provider = loadHubCodexProvider()): string[] {
  if (!provider) return [];
  const name = provider.name.trim();
  const display = (provider.display_name || name).trim();
  const baseUrl = provider.base_url.trim();
  const wireApi = (provider.wire_api || "responses").trim();
  const envKey = (provider.env_key || "").trim();
  const args = [
    "-c", `model_provider="${name}"`,
    "-c", `model_providers.${name}.name="${display}"`,
    "-c", `model_providers.${name}.base_url="${baseUrl}"`,
    "-c", `model_providers.${name}.wire_api="${wireApi}"`,
  ];
  if (envKey) args.push("-c", `model_providers.${name}.env_key="${envKey}"`);
  return args;
}

export function listCachedCodexModels(codexHome = process.env.CODEX_HOME || join(homedir(), ".codex")): string[] {
  try {
    const raw = readFileSync(join(codexHome, "models_cache.json"), "utf8");
    const parsed = JSON.parse(raw);
    const models: any[] = Array.isArray(parsed?.models) ? parsed.models : [];
    const listed = models.filter((m) => m && typeof m.slug === "string" && m.slug.trim() && m.visibility === "list");
    const pool = listed.length ? listed : models.filter((m) => m && typeof m.slug === "string" && m.slug.trim());
    pool.sort(
      (a, b) =>
        (Number(a.priority ?? 999) - Number(b.priority ?? 999)) ||
        String(a.slug).localeCompare(String(b.slug)),
    );
    return [...new Set(pool.map((m) => String(m.slug).trim()))];
  } catch {
    return [];
  }
}

export function resolveDefaultCodexModel(requested?: string, codexHome?: string): string {
  const envModel = (process.env.AUTOLOOP_CODEX_MODEL || "").trim();
  const provider = loadHubCodexProvider();
  const provModel = (provider?.model || "").trim();
  const candidate = (requested && requested !== "auto" ? requested : "") || envModel || provModel;
  if (provider) {
    return candidate || "gpt-6.3-astra";
  }
  const cached = listCachedCodexModels(codexHome);
  if (candidate) {
    if (cached.length > 0 && !cached.includes(candidate)) {
      return cached[0];
    }
    return candidate;
  }
  return cached[0] || "gpt-6-luna";
}
'''


def patch_review_policy_text(text: str) -> str:
    if f"export function {PATCH_MARKER}(" in text:
        return text
    if 'import { createHash } from "node:crypto";' not in text:
        raise ValueError("Unexpected review-policy.ts header")
    out = text.replace(
        'import { createHash } from "node:crypto";\n',
        'import { createHash } from "node:crypto";\n' + POLICY_HELPER + "\n",
        1,
    )
    out, n1 = re.subn(
        r'const DEFAULT_MODEL = "[^"]+";',
        'const defaultModel = () => resolveDefaultCodexModel();',
        out,
        count=1,
    )
    if n1 != 1:
        raise ValueError("Could not locate DEFAULT_MODEL in review-policy.ts")
    out = out.replace("model = DEFAULT_MODEL", "model = defaultModel()")
    out = out.replace("const model = DEFAULT_MODEL;", "const model = defaultModel();")
    return out


def patch_review_text(text: str) -> str:
    if "MODEL_UNSUPPORTED_RE" in text and PATCH_MARKER in text:
        return text
    out = text
    out, n_imp = re.subn(
        r'import \{ reviewCovers, reviewSignature, selectReview, type SharedPolicy \} from "\./review-policy\.ts";',
        'import { codexProviderArgs, listCachedCodexModels, resolveDefaultCodexModel, reviewCovers, reviewSignature, selectReview, type SharedPolicy } from "./review-policy.ts";',
        out,
        count=1,
    )
    if n_imp != 1:
        raise ValueError("Could not locate review-policy.ts import in review.ts")

    out, n_cmd = re.subn(
        r'model = "[^"]+",\n(\s*options: \{ ephemeral\?: boolean; resume\?: string \} = \{\},)',
        r'model = resolveDefaultCodexModel(),\n\1',
        out,
        count=1,
    )
    if n_cmd != 1:
        raise ValueError("Could not locate codexCommand default model in review.ts")

    out, n_ign = re.subn(
        r'(\s*"--ignore-user-config",\n)',
        r'\1    ...codexProviderArgs(),\n',
        out,
        count=1,
    )
    if n_ign != 1:
        raise ValueError("Could not locate --ignore-user-config in review.ts")

    out, n_re = re.subn(
        r'(const SESSION_GONE_RE = [^\n]+;\n)',
        r'\1const MODEL_UNSUPPORTED_RE = /model is not supported|Model metadata for .+ not found|model_not_found|unsupported model/i;\n',
        out,
        count=1,
    )
    if n_re != 1:
        raise ValueError("Could not locate SESSION_GONE_RE in review.ts")

    old_runner_block = re.compile(
        r'  const \{ command, model = "[^"]+" \} = reviewer;\n'
        r'  const makeArgv = \(resume\?: string\) =>\n'
        r'    command \?\? \[\n'
        r'      findProgram\("codex", inTheApp\),\n'
        r'      \.\.\.codexCommand\(output, effort, model, \{ ephemeral: !session\.persist, resume \}\),\n'
        r'    \];',
    )
    new_runner_block = (
        '  const { command } = reviewer;\n'
        '  let model = resolveDefaultCodexModel(reviewer.model);\n'
        '  const makeArgv = (resume?: string, activeModel = model) =>\n'
        '    command ?? [\n'
        '      findProgram("codex", inTheApp),\n'
        '      ...codexCommand(output, effort, activeModel, { ephemeral: !session.persist, resume }),\n'
        '    ];'
    )
    out, n_run = old_runner_block.subn(new_runner_block, out, count=1)
    if n_run != 1:
        raise ValueError("Could not locate runReviewer makeArgv block in review.ts")

    old_catch = (
        '    if (!activeResume || command || !SESSION_GONE_RE.test(errText)) throw error;\n'
        '    if (session.repo && session.prNumber !== undefined) {\n'
        '      clearReviewSlot(session.repo, session.prNumber, session.slot, session.sessionDir);\n'
        '    }\n'
        '    activeResume = undefined;\n'
        '    result = await execReviewerProcess(makeArgv(undefined), snapshotDir, changesFile, input.prompt);'
    )
    new_catch = (
        '    if (!command && activeResume && SESSION_GONE_RE.test(errText)) {\n'
        '      if (session.repo && session.prNumber !== undefined) {\n'
        '        clearReviewSlot(session.repo, session.prNumber, session.slot, session.sessionDir);\n'
        '      }\n'
        '      activeResume = undefined;\n'
        '      result = await execReviewerProcess(makeArgv(undefined, model), snapshotDir, changesFile, input.prompt);\n'
        '    } else if (!command && MODEL_UNSUPPORTED_RE.test(errText)) {\n'
        '      const fallback = listCachedCodexModels().find((slug) => slug !== model);\n'
        '      if (!fallback) throw error;\n'
        '      if (session.repo && session.prNumber !== undefined) {\n'
        '        clearReviewSlot(session.repo, session.prNumber, session.slot, session.sessionDir);\n'
        '      }\n'
        '      model = fallback;\n'
        '      activeResume = undefined;\n'
        '      result = await execReviewerProcess(makeArgv(undefined, model), snapshotDir, changesFile, input.prompt);\n'
        '    } else {\n'
        '      throw error;\n'
        '    }'
    )
    if old_catch not in out:
        raise ValueError("Could not locate runReviewer catch block in review.ts")
    out = out.replace(old_catch, new_catch, 1)

    old_select = '  const reviewers = selectReview(config, agent, required, policy);'
    new_select = (
        '  const reviewers = selectReview(config, agent, required, policy).map((r) =>\n'
        '    r.command ? r : { ...r, model: resolveDefaultCodexModel(r.model) },\n'
        '  );'
    )
    if old_select not in out:
        raise ValueError("Could not locate selectReview call in review.ts")
    out = out.replace(old_select, new_select, 1)

    out, n_slot = re.subn(
        r'const model = reviewer\.model \?\? "[^"]+";',
        'const model = resolveDefaultCodexModel(reviewer.model);',
        out,
        count=1,
    )
    if n_slot != 1:
        raise ValueError("Could not locate slot model fallback in review.ts")
    return out


def apply_patch(delivery_dir: Path, *, check_only: bool = False) -> tuple[bool, list[str]]:
    policy_path = delivery_dir / "review-policy.ts"
    review_path = delivery_dir / "review.ts"
    if not policy_path.exists() or not review_path.exists():
        raise FileNotFoundError(f"Delivery plugin files not found under {delivery_dir}")

    policy_cur = policy_path.read_text(encoding="utf-8")
    review_cur = review_path.read_text(encoding="utf-8")
    policy_bak = policy_path.with_suffix(policy_path.suffix + ".bak-pre-dynamic-model")
    review_bak = review_path.with_suffix(review_path.suffix + ".bak-pre-dynamic-model")

    # If upgrading from an earlier patch revision, derive cleanly from the preserved upstream backup.
    policy_base = policy_bak.read_text(encoding="utf-8") if (policy_bak.exists() and PATCH_MARKER not in policy_cur) else policy_cur
    review_base = review_bak.read_text(encoding="utf-8") if (review_bak.exists() and PATCH_MARKER not in review_cur) else review_cur

    policy_new = patch_review_policy_text(policy_base)
    review_new = patch_review_text(review_base)

    changed: list[str] = []
    if policy_new != policy_cur:
        changed.append(str(policy_path))
    if review_new != review_cur:
        changed.append(str(review_path))

    if check_only:
        return (len(changed) == 0), changed

    for path, cur, bak, new in (
        (policy_path, policy_cur, policy_bak, policy_new),
        (review_path, review_cur, review_bak, review_new),
    ):
        if new != cur:
            if not bak.exists():
                shutil.copy2(path, bak)
            path.write_text(new, encoding="utf-8")
    return True, changed


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Patch delivery plugin for dynamic Codex model & provider resolution.")
    parser.add_argument(
        "--delivery-dir",
        type=Path,
        default=Path.home() / ".agent-autoloop/app/plugins/delivery",
        help="Path to plugins/delivery directory",
    )
    parser.add_argument("--check", action="store_true", help="Exit 0 if already patched, 1 otherwise")
    args = parser.parse_args(argv)
    ok, changed = apply_patch(args.delivery_dir.expanduser(), check_only=args.check)
    if args.check:
        if ok:
            print("DYNAMIC_MODEL_PATCH_OK already patched")
            return 0
        print(f"DYNAMIC_MODEL_PATCH_NEEDED files={changed}")
        return 1
    print(f"DYNAMIC_MODEL_PATCH_APPLIED changed={len(changed)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
