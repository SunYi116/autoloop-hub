#!/usr/bin/env python3
"""Conversational Feishu Ops Agent (`im.message.receive_v1` via dedicated `lark-cli`).

Turns Feishu from one-way decision cards into a real multi-turn conversational Ops Manager:
  - Strict owner-only allowlist (`owner_open_ids`).
  - Per-chat sliding-window session memory (`state/feishu_sessions/<chat_id>.json`) + live
    `ops-state.json` snapshot so the owner can converse naturally across turns.
  - Supports text, rich `post`, `file`, and `image` attachments: downloads files strictly
    into `<root>/inbox/attachments/<YYYY-MM-DD>/<msg_id>-<safe_name>` (size-capped, path-safe,
    never inside public code repos) and carries attachment context into follow-up turns/tasks.
  - Powered by unlimited DeepSeek (`reply` + guarded `actions` allowlist); hard Python
    guardrails prevent direct code edits, redline bypasses, or unauthorized GPU launches.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import brain_index  # noqa: E402
import harvest_collector  # noqa: E402
import hub_config  # noqa: E402
import memory_funnel  # noqa: E402
import ops_inbox  # noqa: E402
import scheduler_worker  # noqa: E402
import self_profile  # noqa: E402
import skill_registry  # noqa: E402
import tasks  # noqa: E402

ROOT = hub_config.ROOT
ALLOWED_CHAT_ACTIONS = frozenset({"intake_todo", "enqueue_routine", "capture_preference", "update_self_note", "evolve_skill"})
TEXT_PREVIEW_EXTS = frozenset({".md", ".txt", ".json", ".csv", ".tsv", ".py", ".yaml", ".yml", ".log"})
_BATCH_ALL_RE = re.compile(r"^\s*(?:全按推荐|全部推荐|全选推荐|all\s+recommended|ok\s+all)\s*$", re.I)
_BATCH_ITEM_RE = re.compile(r"(\d+)\s*[:：\-]?\s*([ABCabc]|跳过|skip)", re.I)


def _parse_batch_reply(reply_text: str, items: list[dict]) -> list[dict]:
    fn = getattr(scheduler_worker, "parse_batch_owner_reply", None)
    if callable(fn):
        return fn(reply_text, items)
    if not items or not isinstance(reply_text, str) or not reply_text.strip():
        return []
    valid = {int(it["num"]): it for it in items if isinstance(it, dict) and "num" in it}
    if _BATCH_ALL_RE.match(reply_text):
        out: list[dict] = []
        for num, it in sorted(valid.items()):
            if it.get("is_redline"):
                out.append({"num": num, "item_id": it.get("item_id", ""), "choice": "hold", "action": "blocked_redline"})
            else:
                out.append({"num": num, "item_id": it.get("item_id", ""), "choice": str(it.get("recommended") or "A").upper(), "action": "select"})
        return out
    dec: dict[int, dict] = {}
    for m in _BATCH_ITEM_RE.finditer(reply_text):
        num = int(m.group(1))
        if num not in valid:
            continue
        raw = m.group(2).strip().lower()
        dec[num] = {
            "num": num,
            "item_id": valid[num].get("item_id", ""),
            "choice": "skip" if raw in ("跳过", "skip") else raw.upper(),
            "action": "skip" if raw in ("跳过", "skip") else "select",
        }
    return [dec[n] for n in sorted(dec)]


def sanitize_attachment_name(raw_name: str, fallback: str = "attachment.bin") -> str:
    """Strip path traversal segments and unsafe characters from an inbound attachment filename."""
    base = Path(str(raw_name or "").replace("\\", "/")).name
    cleaned = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", base).strip("._")
    if not cleaned:
        return fallback
    return cleaned[:96]


def parse_feishu_message_event(event: dict) -> dict | None:
    """Normalize a Feishu `im.message.receive_v1` event payload (raw webhook OR flat `lark-cli` schema)."""
    if not isinstance(event, dict):
        return None
    body = event.get("event") if isinstance(event.get("event"), dict) else event
    sender = body.get("sender") if isinstance(body.get("sender"), dict) else {}
    sender_type = str(body.get("sender_type") or sender.get("sender_type") or "").strip().lower()
    if sender_type == "bot":
        return None
    sender_id_obj = sender.get("sender_id") if isinstance(sender.get("sender_id"), dict) else {}
    flat_sender_id = body.get("sender_id") if isinstance(body.get("sender_id"), str) else ""
    sender_open_id = str(
        sender_id_obj.get("open_id")
        or body.get("sender_open_id")
        or flat_sender_id
        or ""
    ).strip()
    msg = body.get("message") if isinstance(body.get("message"), dict) else body
    message_id = str(msg.get("message_id") or msg.get("id") or "").strip()
    chat_id = str(msg.get("chat_id") or sender_open_id or "default").strip()
    msg_type = str(msg.get("message_type") or msg.get("msg_type") or "text").strip().lower()
    raw_content = msg.get("content")
    if isinstance(raw_content, str):
        try:
            content = json.loads(raw_content)
        except json.JSONDecodeError:
            content = {"text": raw_content}
    elif isinstance(raw_content, dict):
        content = raw_content
    else:
        content = {}

    text = ""
    attachment: dict | None = None
    if msg_type == "text":
        text = str(content.get("text") or "").strip()
    elif msg_type == "post":
        parts: list[str] = []
        title = str(content.get("title") or "").strip()
        if title:
            parts.append(title)
        for para in content.get("content") or []:
            if isinstance(para, list):
                for node in para:
                    if isinstance(node, dict) and node.get("text"):
                        parts.append(str(node["text"]))
        text = "\n".join(parts).strip()
    elif msg_type == "file":
        fkey = str(content.get("file_key") or "").strip()
        fname = sanitize_attachment_name(str(content.get("file_name") or "file.bin"))
        declared_size = content.get("file_size") or content.get("size")
        try:
            declared_int = int(declared_size) if declared_size is not None else None
        except (TypeError, ValueError):
            declared_int = None
        if fkey:
            attachment = {"kind": "file", "file_key": fkey, "name": fname, "declared_size": declared_int}
            text = f"[上传文件] {fname}"
    elif msg_type == "image":
        ikey = str(content.get("image_key") or "").strip()
        if ikey:
            attachment = {"kind": "image", "file_key": ikey, "name": f"{ikey[:12]}.png"}
            text = f"[上传图片] {attachment['name']}"
    else:
        text = str(content.get("text") or "").strip()

    if not message_id and not text and not attachment:
        return None
    return {
        "sender_open_id": sender_open_id,
        "chat_id": chat_id,
        "message_id": message_id or f"msg-{int(time.time())}",
        "msg_type": msg_type,
        "text": text,
        "attachment": attachment,
    }


def _session_path(root: Path, chat_id: str) -> Path:
    safe_chat = re.sub(r"[^A-Za-z0-9._-]+", "_", chat_id)[:64] or "default"
    return Path(root) / "state" / "feishu_sessions" / f"{safe_chat}.json"


def load_session(root: Path, chat_id: str) -> dict:
    p = _session_path(root, chat_id)
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("turns", [])
                data.setdefault("attachments", [])
                data.setdefault("seen_message_ids", [])
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"chat_id": chat_id, "turns": [], "attachments": [], "seen_message_ids": []}


def save_session(root: Path, chat_id: str, session: dict, *, max_turns: int = 12) -> None:
    p = _session_path(root, chat_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    session["turns"] = list(session.get("turns") or [])[-max(2, int(max_turns)) :]
    session["attachments"] = list(session.get("attachments") or [])[-10:]
    session["seen_message_ids"] = list(session.get("seen_message_ids") or [])[-100:]
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(session, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def save_inbound_attachment(
    root: Path,
    message_id: str,
    attachment: dict,
    *,
    cfg: dict,
    download_fn=None,
) -> dict:
    """Download a Feishu file/image strictly inside `<root>/<attachments_dir>/<YYYY-MM-DD>/`."""
    root = Path(root)
    rel_base = Path(str(cfg.get("attachments_dir") or "inbox/attachments"))
    date_str = time.strftime("%Y-%m-%d", time.gmtime())
    dest_dir = (root / rel_base / date_str).resolve()
    root_resolved = root.resolve()
    if root_resolved not in dest_dir.parents and dest_dir != root_resolved:
        raise ValueError("attachments_dir escapes hub root")
    dest_dir.mkdir(parents=True, exist_ok=True)

    safe_msg = re.sub(r"[^A-Za-z0-9_-]+", "", message_id)[:24] or "msg"
    safe_name = sanitize_attachment_name(attachment.get("name") or "file.bin")
    dest_path = dest_dir / f"{safe_msg}-{safe_name}"
    max_bytes = max(1, int(cfg.get("max_attachment_mb") or 25)) * 1024 * 1024

    declared = attachment.get("declared_size")
    if isinstance(declared, int) and declared > max_bytes:
        raise ValueError(f"attachment declared size ({declared} B) exceeds {cfg.get('max_attachment_mb', 25)} MB limit")
    try:
        free_bytes = shutil.disk_usage(dest_dir).free
        if free_bytes < max_bytes + 50 * 1024 * 1024:
            raise ValueError("insufficient free disk space for attachment download")
    except OSError:
        pass

    if download_fn is not None:
        download_fn(message_id, attachment["file_key"], attachment["kind"], dest_path)
    else:
        lark_bin = os.path.expanduser(str(cfg.get("lark_bin") or "~/.local/bin/lark-cli"))
        subprocess.run(
            [
                lark_bin, "im", "+messages-resources-download",
                "--message-id", message_id,
                "--file-key", str(attachment["file_key"]),
                "--type", str(attachment["kind"]),
                "--output", dest_path.name,
                "--as", "bot",
            ],
            cwd=str(dest_dir),
            capture_output=True, text=True, timeout=60, check=True,
            **hub_config.subprocess_kwargs(),
        )

    if not dest_path.is_file():
        raise ValueError("attachment download did not produce a file")
    size = dest_path.stat().st_size
    if size <= 0:
        dest_path.unlink(missing_ok=True)
        raise ValueError("attachment downloaded empty (0 bytes)")
    if size > max_bytes:
        dest_path.unlink(missing_ok=True)
        raise ValueError(f"attachment exceeds {cfg.get('max_attachment_mb', 25)} MB limit")

    ext = dest_path.suffix.lower()
    preview = ""
    if ext in TEXT_PREVIEW_EXTS and dest_path.is_file():
        preview = brain_index.sanitize_brain_text(dest_path.read_text(encoding="utf-8", errors="replace")[:1200])
    rel_path = dest_path.relative_to(root_resolved).as_posix()
    return {
        "name": safe_name,
        "kind": attachment["kind"],
        "ext": ext,
        "size": size,
        "rel_path": rel_path,
        "preview": preview,
    }


def _deepseek_chat_turn(
    user_text: str,
    session: dict,
    ops_state: dict,
    batch_card: dict | None,
    *,
    private_skills_dir: Path | None = None,
) -> dict:
    """Conversational DeepSeek turn returning natural Chinese reply + optional guarded actions."""
    cfg = hub_config.scheduler_config()
    ds = cfg.get("deepseek") if isinstance(cfg.get("deepseek"), dict) else {}
    base_url = (os.environ.get("DEEPSEEK_BASE_URL") or str(ds.get("base_url") or "")).strip().rstrip("/")
    env_key = str(ds.get("env_key") or "DEEPSEEK_API_KEY").strip() or "DEEPSEEK_API_KEY"
    api_key = (os.environ.get(env_key) or "").strip()
    model = (os.environ.get("DEEPSEEK_MODEL") or str(ds.get("model") or "deepseek-chat")).strip()
    if not base_url or not api_key:
        return {"reply": "收到！当前 DeepSeek 接口未配置，已先把你的消息记入会话。", "actions": []}

    sys_prompt = (
        "你是主人专属的 Autoloop 飞书值班主管 Agent（无限额度 DeepSeek 驱动）。你可以像正常助理一样多轮自然交流，"
        "结合实时 ops-state 回答进展、澄清模糊需求、接收文件并分派任务。\n"
        "硬边界：绝不直接改源码、绝不合 PR、绝不擅自开新 GPU 实验或覆盖红线决策。\n"
        "必须输出严格 JSON：\n"
        '{"reply": "给主人的自然中文回复（清晰简洁，遇模糊需求用 <=4 行先对齐再干）", '
        '"actions": ['
        '{"action": "intake_todo", "title": "...", "repo": "owner/repo", "routine": false, "details": "..."}, '
        '{"action": "enqueue_routine", "title": "...", "goal": "...", "domain": "group-meeting|academic-ppt|exam-study|coursework-doc|general", "delivery_target": "feishu|notion|local", "use_recent_attachments": true}, '
        '{"action": "capture_preference", "domain": "...", "feedback": "主人原话偏好"}, '
        '{"action": "evolve_skill", "skill": "academic-ppt|group-meeting-report|unslop|...", "signal_type": "taste_upgrade|requirement_change|correction|deprecation", "feedback": "主人提到的品味升级/需求变化/技能修正"}, '
        '{"action": "update_self_note", "target": "auto|now|career|resources|preferences", "text": "随口提到的新现状/设备资源/实习规划/偏好（不改核心 identity）"} '
        "]}\n"
        "若只是纯聊进度/提问/澄清，actions 留空数组 []。\n\n"
        f"当前实时中台快照：{json.dumps(ops_state, ensure_ascii=False)[:3500]}\n"
        f"近期上传附件：{json.dumps(session.get('attachments') or [], ensure_ascii=False)[:1500]}\n"
        f"当前待批复聚合卡：{json.dumps(batch_card or {}, ensure_ascii=False)[:1500]}"
    )
    matched_skills = skill_registry.select_skills_for_task(
        user_text,
        private_dir=private_skills_dir,
        limit=2,
        max_total_chars=2400,
    )
    if matched_skills:
        sys_prompt += skill_registry.format_skills_prompt_block(matched_skills)
    messages = [{"role": "system", "content": sys_prompt}]
    for t in (session.get("turns") or [])[-10:]:
        role = "assistant" if t.get("role") == "assistant" else "user"
        messages.append({"role": role, "content": str(t.get("content") or "")[:1200]})
    messages.append({"role": "user", "content": user_text[:2500]})

    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    body = json.dumps({
        "model": model,
        "temperature": 0.25,
        "response_format": {"type": "json_object"},
        "messages": messages,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        content = str((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "")
        parsed = scheduler_worker._extract_json_object(content)
        if parsed and isinstance(parsed.get("reply"), str):
            return parsed
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        pass
    return {"reply": "收到，我刚才调用模型超时了，麻烦稍后再发一次。", "actions": []}


def handle_inbound_event(
    db,
    root: Path,
    raw_event: dict,
    *,
    llm_fn=None,
    download_fn=None,
    cfg: dict | None = None,
) -> dict:
    """Process one inbound Feishu message with owner auth, attachment intake, multi-turn memory & guarded actions."""
    root = Path(root)
    fcfg = dict(cfg) if isinstance(cfg, dict) else hub_config.feishu_chat_config()
    parsed = parse_feishu_message_event(raw_event)
    if not parsed:
        return {"status": "ignored_empty"}

    allowed_owners = {str(x).strip() for x in (fcfg.get("owner_open_ids") or []) if str(x).strip()}
    # Fail closed: require at least one configured owner_open_id and exact sender match.
    if not allowed_owners or parsed["sender_open_id"] not in allowed_owners:
        return {"status": "rejected_unauthorized", "sender": parsed["sender_open_id"]}

    session = load_session(root, parsed["chat_id"])
    msg_id = parsed["message_id"]
    if msg_id and msg_id in (session.get("seen_message_ids") or []):
        return {"status": "duplicate_ignored", "chat_id": parsed["chat_id"], "message_id": msg_id}
    if msg_id:
        session.setdefault("seen_message_ids", []).append(msg_id)
    saved_att: dict | None = None
    if parsed.get("attachment"):
        try:
            saved_att = save_inbound_attachment(
                root,
                parsed["message_id"],
                parsed["attachment"],
                cfg=fcfg,
                download_fn=download_fn,
            )
            session.setdefault("attachments", []).append(saved_att)
        except Exception as exc:
            err_reply = f"附件接收失败：{brain_index.sanitize_brain_text(str(exc))[:140]}"
            return {"status": "attachment_error", "chat_id": parsed["chat_id"], "reply": err_reply, "executed": []}

    user_text = parsed["text"]
    if saved_att and parsed["msg_type"] in ("file", "image"):
        reply = (
            f"已收好附件 `{saved_att['name']}`（{saved_att['size']} B，存于 `{saved_att['rel_path']}`）。"
            "直接告诉我你要拿它做什么（比如写汇报、做 PPT、整理复习资料或提代码需求）就行。"
        )
        session["turns"].append({"role": "user", "content": user_text})
        session["turns"].append({"role": "assistant", "content": reply})
        save_session(root, parsed["chat_id"], session, max_turns=int(fcfg.get("max_history_turns") or 12))
        return {"status": "attachment_saved", "chat_id": parsed["chat_id"], "attachment": saved_att, "reply": reply, "executed": []}

    # Fast deterministic path: bulk reply to latest batch card (`全按推荐` / `1A 2B 3跳过`)
    batch_path = root / "state" / "latest_batch_card.json"
    batch_card: dict | None = None
    if batch_path.is_file():
        try:
            batch_card = json.loads(batch_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            batch_card = None
    if batch_card and isinstance(batch_card.get("items"), list) and batch_card["items"]:
        applied_items = batch_card.get("applied_items") if isinstance(batch_card.get("applied_items"), dict) else {}
        pending_items = [
            it for it in batch_card["items"]
            if isinstance(it, dict) and str(it.get("item_id") or it.get("num")) not in applied_items
        ]
        if pending_items and scheduler_worker.is_strict_batch_reply(user_text):
            bulk_decisions = _parse_batch_reply(user_text, pending_items)
            if bulk_decisions:
                applied = scheduler_worker.apply_batch_owner_reply(db, root, user_text)
                summary_bits = [f"#{d['num']}->{d['action']}({d['choice']})" for d in bulk_decisions]
                redline_held = [d["num"] for d in bulk_decisions if d["action"] == "blocked_redline"]
                exec_notes = list(applied.get("action_summaries") or [])
                reply = "已收到批量批复：" + "、".join(summary_bits) + "。"
                if exec_notes:
                    reply += "\n已执行：" + "；".join(exec_notes) + "。"
                if redline_held:
                    reply += f"\n注意第 {redline_held} 项标有 [红线]，未自动放行，请单独回复如 `{redline_held[0]}A` 显式确认。"
                session["turns"].append({"role": "user", "content": user_text})
                session["turns"].append({"role": "assistant", "content": reply})
                save_session(root, parsed["chat_id"], session, max_turns=int(fcfg.get("max_history_turns") or 12))
                return {
                    "status": "batch_replied",
                    "chat_id": parsed["chat_id"],
                    "decisions": bulk_decisions,
                    "applied": applied,
                    "reply": reply,
                    "executed": exec_notes,
                }

    ops_state: dict = {}
    ops_path = root / "state" / "ops-state.json"
    if ops_path.is_file():
        try:
            ops_state = json.loads(ops_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ops_state = {}

    if llm_fn is not None:
        out = llm_fn(user_text, session, ops_state, batch_card)
    else:
        out = _deepseek_chat_turn(
            user_text,
            session,
            ops_state,
            batch_card,
            private_skills_dir=root / "brain" / "skills",
        )
    reply_text = brain_index.sanitize_brain_text(str(out.get("reply") or "收到。")).strip()[:3000]
    raw_actions = out.get("actions") if isinstance(out.get("actions"), list) else []

    executed: list[dict] = []
    skipped: list[dict] = []
    for act in raw_actions[:4]:
        if not isinstance(act, dict):
            continue
        aname = str(act.get("action") or "").strip()
        if aname not in ALLOWED_CHAT_ACTIONS:
            skipped.append({"action": aname, "reason": "disallowed_action"})
            continue
        if aname == "intake_todo":
            title = str(act.get("title") or "").strip()
            if not title:
                continue
            res = ops_inbox.append_todo(
                root,
                title,
                repo=act.get("repo"),
                routine=bool(act.get("routine", False)),
                details=str(act.get("details") or ""),
                attachments=session.get("attachments") if act.get("use_recent_attachments") else None,
                source="feishu-chat",
            )
            executed.append({"action": "intake_todo", "line": res["line"]})
        elif aname == "enqueue_routine":
            title = str(act.get("title") or "").strip()
            goal = str(act.get("goal") or title).strip()
            if not title:
                continue
            atts = session.get("attachments")[-3:] if act.get("use_recent_attachments") else None
            try:
                tid = ops_inbox.enqueue_routine_task(
                    db,
                    title,
                    goal,
                    domain=act.get("domain"),
                    delivery_target=str(act.get("delivery_target") or "feishu"),
                    attachments=atts,
                    source="feishu-chat",
                )
                executed.append({"action": "enqueue_routine", "task_id": tid})
            except ValueError as exc:
                skipped.append({"action": "enqueue_routine", "reason": str(exc)[:140]})
        elif aname == "capture_preference":
            fb = harvest_collector.sanitize_private_text(str(act.get("feedback") or "")).strip()
            if fb:
                c = memory_funnel.capture_correction_candidate(
                    root,
                    str(act.get("domain") or "general"),
                    fb,
                    source_context="feishu-chat",
                )
                live_res = self_profile.update_self_note(
                    root / "brain",
                    fb,
                    target="auto",
                    source="feishu-chat",
                )
                executed.append({"action": "capture_preference", "digest": c["digest"], "self_file": live_res.get("file", "")})
        elif aname == "evolve_skill":
            sk_name = str(act.get("skill") or "general").strip()
            fb = harvest_collector.sanitize_private_text(str(act.get("feedback") or "")).strip()
            if fb:
                sig = skill_registry.capture_skill_signal(
                    root / "brain",
                    sk_name,
                    fb,
                    signal_type=str(act.get("signal_type") or "taste_upgrade"),
                    domain=str(act.get("domain") or "general"),
                    source_context="feishu-chat",
                )
                executed.append({"action": "evolve_skill", "skill": sig["skill"], "file": sig["file"]})
        elif aname == "update_self_note":
            note_text = str(act.get("text") or act.get("note") or "").strip()
            raw_target = str(act.get("target") or "auto").strip().lower()
            # Guardrail: chat auto-updates never silently overwrite core identity.md.
            safe_target = raw_target if raw_target in ("auto", "now", "career", "resources", "preferences") else "auto"
            if note_text:
                live_res = self_profile.update_self_note(
                    root / "brain",
                    note_text,
                    target=safe_target,
                    source="feishu-chat",
                )
                executed.append({"action": "update_self_note", "updated": live_res.get("updated", False), "file": live_res.get("file", "")})

    session["turns"].append({"role": "user", "content": user_text})
    session["turns"].append({"role": "assistant", "content": reply_text})
    save_session(root, parsed["chat_id"], session, max_turns=int(fcfg.get("max_history_turns") or 12))
    return {
        "status": "replied",
        "chat_id": parsed["chat_id"],
        "reply": reply_text,
        "executed": executed,
        "skipped": skipped,
    }


def _send_feishu_reply(message_id: str, chat_id: str, reply_text: str, cfg: dict, *, runner=None) -> bool:
    lark_bin = os.path.expanduser(str(cfg.get("lark_bin") or "~/.local/bin/lark-cli"))
    run_fn = runner or subprocess.run
    res = run_fn(
        [
            lark_bin, "im", "+messages-reply",
            "--message-id", message_id,
            "--text", reply_text,
            "--as", "bot",
        ],
        capture_output=True, text=True, timeout=30, check=False,
        **hub_config.subprocess_kwargs(),
    )
    if res.returncode == 0:
        return True
    if chat_id and chat_id.startswith("oc_"):
        res2 = run_fn(
            [
                lark_bin, "im", "+messages-send",
                "--chat-id", chat_id,
                "--text", reply_text,
                "--as", "bot",
            ],
            capture_output=True, text=True, timeout=30, check=False,
            **hub_config.subprocess_kwargs(),
        )
        if res2.returncode == 0:
            return True
        print(f"[feishu_ops_chat] reply+send failed: {(res2.stderr or res2.stdout).strip()[:200]}", flush=True)
        return False
    print(f"[feishu_ops_chat] reply failed: {(res.stderr or res.stdout).strip()[:200]}", flush=True)
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Conversational Feishu Ops Agent (`im.message.receive_v1`).")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--once-json", default="", help="Process a single JSON event payload from file (smoke test)")
    args = ap.parse_args(argv)

    target_root = Path(args.root).expanduser().resolve()
    fcfg = hub_config.feishu_chat_config()
    old_tasks_root = tasks.ROOT
    tasks.ROOT = target_root / "tasks"
    try:
        if args.once_json:
            ev = json.loads(Path(args.once_json).read_text(encoding="utf-8"))
            with closing(tasks.connect()) as db:
                res = handle_inbound_event(db, target_root, ev, cfg=fcfg)
            print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
            return 0
        if not fcfg.get("enabled"):
            print("[feishu_ops_chat] disabled in hub-config.json (set feishu_chat.enabled=true)", flush=True)
            return 0
        lark_bin = os.path.expanduser(str(fcfg.get("lark_bin") or "~/.local/bin/lark-cli"))
        print(f"[feishu_ops_chat] starting listener via {lark_bin}", flush=True)
        proc = subprocess.Popen(
            [lark_bin, "event", "consume", "im.message.receive_v1", "--as", "bot"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            text=True,
            encoding="utf-8",
            errors="replace",
            **hub_config.subprocess_kwargs(),
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            try:
                with closing(tasks.connect()) as db:
                    res = handle_inbound_event(db, target_root, ev, cfg=fcfg)
                parsed = parse_feishu_message_event(ev)
                print(
                    f"[feishu_ops_chat] event status={res.get('status')} msg={(parsed or {}).get('message_id', '')}",
                    flush=True,
                )
                if parsed and res.get("reply"):
                    _send_feishu_reply(parsed["message_id"], parsed["chat_id"], res["reply"], fcfg)
            except Exception as exc:
                print(f"[feishu_ops_chat] error handling event: {exc}", flush=True)
        rc = proc.wait()
        print(f"[feishu_ops_chat] listener EOF (rc={rc}); exiting non-zero for supervisor restart", flush=True)
        return rc if rc != 0 else 1
    finally:
        tasks.ROOT = old_tasks_root
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
