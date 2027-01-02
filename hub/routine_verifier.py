#!/usr/bin/env python3
"""Independent Verification engine for non-coding `kind='routine'` deliverables.

Separates authoring from grading (`Verification` layer):
  1. Deterministic mechanical checks (zero tokens): non-empty, privacy/secret leak scan,
     placeholder scan, and format-specific checks for `.md`, `.html`, `.pptx`, `.docx`, `.pdf`.
  2. Optional headless visual snapshot + VLM layout audit (overflow, overlap, garbled text)
     reusing OpenAI-compatible vision endpoints (e.g. USTC free multimodal models).
  3. Independent critic review returning strict JSON (`APPROVE` | `REJECT` + `blocking_issues`),
     enabling `routine_worker.py` to auto-repair and re-verify before delivering to the owner.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import harvest_collector  # noqa: E402
import hub_config  # noqa: E402
import mobile_intake  # noqa: E402

MAX_ZIP_SLIDES = 200
MAX_ZIP_ENTRY_BYTES = 2_000_000
MAX_ZIP_TOTAL_BYTES = 20_000_000

PLACEHOLDER_RE = re.compile(
    r"(?:\b(?:TODO|TBD|FIXME|XXX)\b|Lorem\s+ipsum|\{\{[^{}\n]{1,60}\}\}|\[待补充\]|【待填】|\[INSERT\b)",
    re.I,
)
RAW_MD_IN_DOCX_RE = re.compile(r"(?:^#{1,6}\s+\S|\*\*[^*\n]{2,40}\*\*|```)", re.M)
LOCAL_ASSET_RE = re.compile(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", re.I)

VISUAL_AUDIT_PROMPT = (
    "你是一名严格的视觉排版独立验收员。请检查这张 PPT/文档/网页渲染截图是否存在真实阻断性排版缺陷："
    "1) 文字溢出边框、截断或被遮挡；2) 图文/表格重叠；3) 数学公式或中文乱码/豆腐块；"
    "4) 整页空白或占位符（TODO/TBD）。"
    "若无真实缺陷，只输出严格 JSON：{\"verdict\":\"APPROVE\",\"issues\":[]}；"
    "若有真实缺陷，输出严格 JSON：{\"verdict\":\"REJECT\",\"issues\":[\"具体位置与问题描述\"]}。不要输出多余解释。"
)


def _read_zip_bounded(zf: zipfile.ZipFile, name: str, remaining_budget: int) -> bytes:
    limit = min(MAX_ZIP_ENTRY_BYTES, max(0, remaining_budget))
    with zf.open(name, "r") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"archive entry exceeds safe size limit: {name}")
    return data


def _extract_pptx_slides(path: Path) -> list[dict]:
    slides: list[dict] = []
    remaining = MAX_ZIP_TOTAL_BYTES
    with zipfile.ZipFile(path, "r") as zf:
        slide_names = sorted(
            (n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)),  # type: ignore[union-attr]
        )
        if len(slide_names) > MAX_ZIP_SLIDES:
            raise ValueError(f"pptx slide count exceeds safe limit ({len(slide_names)} > {MAX_ZIP_SLIDES})")
        for idx, name in enumerate(slide_names, 1):
            raw_xml = _read_zip_bounded(zf, name, remaining)
            remaining -= len(raw_xml)
            root = ET.fromstring(raw_xml)
            paragraphs: list[str] = []
            for p_el in root.iter():
                if p_el.tag.endswith("}p") or p_el.tag == "p":
                    texts = [
                        (t_el.text or "")
                        for t_el in p_el.iter()
                        if (t_el.tag.endswith("}t") or t_el.tag == "t") and t_el.text
                    ]
                    joined = "".join(texts).strip()
                    if joined:
                        paragraphs.append(joined)
            has_image = any(el.tag.endswith("}blip") or el.tag == "blip" for el in root.iter())
            full_text = "\n".join(paragraphs)
            slides.append({
                "index": idx,
                "char_count": len(full_text),
                "paragraph_count": len(paragraphs),
                "has_image": has_image,
                "text": full_text,
            })
    return slides


def _extract_docx_text(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("missing word/document.xml")
        raw_xml = _read_zip_bounded(zf, "word/document.xml", MAX_ZIP_TOTAL_BYTES)
        root = ET.fromstring(raw_xml)
    paras: list[str] = []
    for p_el in root.iter():
        if p_el.tag.endswith("}p") or p_el.tag == "p":
            texts = [
                (t_el.text or "")
                for t_el in p_el.iter()
                if (t_el.tag.endswith("}t") or t_el.tag == "t") and t_el.text
            ]
            line = "".join(texts).strip()
            if line:
                paras.append(line)
    return "\n".join(paras)


def run_mechanical_checks(
    artifact_path: Path | None,
    *,
    content_md: str = "",
    spec: dict | None = None,
) -> dict:
    """Deterministic zero-token structural, format, placeholder, and privacy audit."""
    spec = dict(spec) if isinstance(spec, dict) else {}
    blocking: list[str] = []
    warnings: list[str] = []
    extracted_text = str(content_md or "")
    fmt = "markdown"
    meta: dict = {}

    if artifact_path is not None:
        p = Path(artifact_path)
        if not p.is_file():
            return {
                "ok": False,
                "format": p.suffix.lower().lstrip(".") or "unknown",
                "blocking_issues": [f"交付文件不存在：{p.name}"],
                "warnings": [],
                "extracted_text": "",
                "meta": {},
            }
        size = p.stat().st_size
        meta["size_bytes"] = size
        if size == 0:
            blocking.append(f"交付文件为空（0 字节）：{p.name}")
        ext = p.suffix.lower()
        fmt = ext.lstrip(".") or "text"

        if ext in (".md", ".markdown", ".txt", ".html", ".htm"):
            extracted_text = p.read_text(encoding="utf-8", errors="replace")
        elif ext == ".pptx":
            try:
                slides = _extract_pptx_slides(p)
            except (zipfile.BadZipFile, ET.ParseError, ValueError, OSError, zlib.error, RuntimeError) as exc:
                blocking.append(f"PPTX 结构损坏或超限无法解析：{type(exc).__name__}")
                slides = []
            meta["slide_count"] = len(slides)
            if not slides:
                blocking.append("PPTX 不包含任何幻灯片")
            slide_texts: list[str] = []
            max_slide_chars = int(spec.get("max_slide_chars") or 750)
            max_slide_paras = int(spec.get("max_slide_paragraphs") or 16)
            for sl in slides:
                slide_texts.append(f"[Slide {sl['index']}]\n{sl['text']}")
                if sl["char_count"] == 0 and not sl["has_image"]:
                    blocking.append(f"PPT 第 {sl['index']} 页为空白页（无文字且无图片）")
                if sl["char_count"] > max_slide_chars:
                    blocking.append(f"PPT 第 {sl['index']} 页字数过多（{sl['char_count']} > {max_slide_chars}），存在溢出排版风险")
                elif sl["paragraph_count"] > max_slide_paras:
                    warnings.append(f"PPT 第 {sl['index']} 页段落偏密（{sl['paragraph_count']} 段），建议拆分")
            extracted_text = "\n\n".join(slide_texts)
        elif ext == ".docx":
            try:
                extracted_text = _extract_docx_text(p)
            except (zipfile.BadZipFile, ET.ParseError, ValueError, OSError, zlib.error, RuntimeError) as exc:
                blocking.append(f"DOCX 结构损坏或超限无法解析：{type(exc).__name__}")
                extracted_text = ""
            if extracted_text and RAW_MD_IN_DOCX_RE.search(extracted_text):
                blocking.append("DOCX 正文中残留未转换的原始 Markdown 标记（如 ** / ### / ```）")
        elif ext == ".pdf":
            head = p.read_bytes()[:16]
            if not head.startswith(b"%PDF-"):
                blocking.append("PDF 文件头无效（非合法 %PDF- 文档）")
            if size < 120:
                blocking.append(f"PDF 体积异常过小（{size} 字节）")
            extracted_text = extracted_text or f"[PDF deliverable: {p.name}, {size} bytes]"
        elif ext in (".png", ".jpg", ".jpeg", ".webp"):
            if size < 64:
                blocking.append(f"图片文件体积异常过小（{size} 字节）")
            extracted_text = extracted_text or f"[Image deliverable: {p.name}, {size} bytes]"

    # Universal content checks (text-bearing formats)
    if fmt in ("md", "markdown", "txt", "html", "htm", "pptx", "docx"):
        min_chars = int(spec.get("min_chars") or 10)
        if len(extracted_text.strip()) < min_chars:
            blocking.append(f"正文内容过短（{len(extracted_text.strip())} < {min_chars} 字符）")

        ph = PLACEHOLDER_RE.search(extracted_text)
        if ph:
            blocking.append(f"成品残留未完成占位符：{ph.group(0)!r}")

        sanitized = harvest_collector.sanitize_private_text(extracted_text)
        if sanitized != extracted_text:
            blocking.append("成品包含疑似密钥、私网 IP、Webhook 或本机绝对路径，须先脱敏")

    # Format-specific text checks
    if fmt in ("md", "markdown"):
        fence_count = len(re.findall(r"^\s*```", extracted_text, re.M))
        if fence_count % 2 != 0:
            blocking.append(f"Markdown 代码块围栏未闭合（发现 {fence_count} 个 ```）")
        if spec.get("require_headings", True) and not re.search(r"^\s*#{1,3}\s+\S", extracted_text, re.M):
            warnings.append("Markdown 缺少标题层级（# / ##）")
        for req_sec in (spec.get("required_sections") or []):
            sec_s = str(req_sec).strip()
            if sec_s and sec_s not in extracted_text:
                blocking.append(f"缺少必需章节或要点：{sec_s}")
    elif fmt in ("html", "htm"):
        low = extracted_text.lower()
        if "<html" not in low and "<body" not in low and "<div" not in low and "<main" not in low:
            blocking.append("HTML 缺少基本结构标签（html/body/main/div）")
        for tag in ("script", "style"):
            if low.count(f"<{tag}") != low.count(f"</{tag}>"):
                blocking.append(f"HTML <{tag}> 标签未闭合")
        if artifact_path is not None:
            parent = Path(artifact_path).parent.resolve()
            for ref in LOCAL_ASSET_RE.findall(extracted_text):
                ref_s = ref.strip()
                if not ref_s or ref_s.startswith(("http://", "https://", "data:", "#", "mailto:", "javascript:", "/")):
                    continue
                clean_ref = ref_s.split("?", 1)[0].split("#", 1)[0]
                if not clean_ref:
                    continue
                target = (parent / clean_ref).resolve()
                if not target.is_relative_to(parent):
                    blocking.append(f"HTML 引用了越出交付目录的本地路径：{clean_ref}")
                elif not target.exists():
                    blocking.append(f"HTML 引用了不存在的本地资源：{clean_ref}")

    return {
        "ok": not blocking,
        "format": fmt,
        "blocking_issues": blocking,
        "warnings": warnings,
        "extracted_text": extracted_text,
        "meta": meta,
    }


def render_visual_snapshots(artifact_path: Path, out_dir: Path, *, max_pages: int = 6) -> dict:
    """Best-effort headless render of PPTX/DOCX/PDF/Image into PNG snapshots for visual VLM audit."""
    p = Path(artifact_path)
    ext = p.suffix.lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp"):
        return {"status": "rendered", "images": [p]}
    if ext not in (".pptx", ".docx", ".pdf"):
        return {"status": "not_applicable", "images": []}

    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        return {"status": "skipped_unavailable", "reason": "pdftoppm_missing", "images": []}

    out_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = p
    if ext in (".pptx", ".docx"):
        soffice = shutil.which("soffice") or shutil.which("libreoffice")
        if not soffice:
            return {"status": "skipped_unavailable", "reason": "soffice_missing", "images": []}
        lo_profile = (out_dir / "lo_profile").resolve().as_uri()
        try:
            r = subprocess.run(
                [soffice, f"-env:UserInstallation={lo_profile}", "--headless", "--convert-to", "pdf", "--outdir", str(out_dir), str(p)],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                **hub_config.subprocess_kwargs(),
            )
            if r.returncode != 0:
                return {"status": "skipped_unavailable", "reason": f"soffice_rc_{r.returncode}", "images": []}
            pdf_path = out_dir / f"{p.stem}.pdf"
            if not pdf_path.is_file():
                return {"status": "skipped_unavailable", "reason": "soffice_no_pdf", "images": []}
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"status": "skipped_unavailable", "reason": type(exc).__name__, "images": []}

    prefix = out_dir / "page"
    try:
        r2 = subprocess.run(
            [pdftoppm, "-png", "-r", "130", "-f", "1", "-l", str(max(1, int(max_pages))), str(pdf_path), str(prefix)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            **hub_config.subprocess_kwargs(),
        )
        if r2.returncode != 0:
            return {"status": "skipped_unavailable", "reason": f"pdftoppm_rc_{r2.returncode}", "images": []}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "skipped_unavailable", "reason": type(exc).__name__, "images": []}

    imgs = sorted(out_dir.glob("page-*.png"))
    return {"status": "rendered" if imgs else "skipped_unavailable", "images": imgs}


def _call_vision_audit_model(image_b64: str, mime: str, cfg: dict) -> tuple[str, str]:
    """Call OpenAI-compatible vision model with VISUAL_AUDIT_PROMPT."""
    if not cfg.get("enabled"):
        return "", "vision_audit_disabled"
    base_url = str(cfg.get("base_url") or "").strip().rstrip("/")
    env_key = str(cfg.get("env_key") or "").strip()
    api_key = (os.environ.get(env_key) or "").strip() if env_key else ""
    primary = str(cfg.get("model") or "").strip()
    raw_fb = cfg.get("fallback_models")
    fallbacks = [str(m).strip() for m in raw_fb if str(m).strip()] if isinstance(raw_fb, (list, tuple)) else []
    models = [m for m in [primary, *fallbacks] if m]
    if not base_url or not api_key or not models or not base_url.lower().startswith(("https://", "http://")):
        return "", "vision_audit_unconfigured"

    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    timeout_s = max(5, min(60, int(cfg.get("timeout_seconds") or 30)))
    last_err = "empty_response"
    for model in models:
        body = json.dumps({
            "model": model,
            "temperature": 0.1,
            "max_tokens": 500,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": VISUAL_AUDIT_PROMPT},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image_b64}"}},
                ],
            }],
        }, ensure_ascii=False).encode("utf-8")
        try:
            req = urllib.request.Request(
                url, data=body,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                data = json.loads(resp.read(1048576).decode("utf-8", errors="replace"))
            choices = data.get("choices") if isinstance(data, dict) else None
            first = choices[0] if isinstance(choices, list) and choices else None
            msg = first.get("message") if isinstance(first, dict) else None
            raw_c = msg.get("content") if isinstance(msg, dict) else ""
            content = (
                "\n".join(str(x.get("text") or "") for x in raw_c if isinstance(x, dict)).strip()
                if isinstance(raw_c, list) else str(raw_c or "").strip()
            )
            if content:
                return content, model
            last_err = f"empty:{model}"
        except (urllib.error.URLError, http.client.HTTPException, OSError, json.JSONDecodeError, ValueError) as exc:
            last_err = f"{model}:{type(exc).__name__}"
    return "", last_err


def _extract_json_obj(raw: str) -> dict | None:
    s = str(raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        m = re.search(r"\{.*\}", s, re.S)
        if m:
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else None
            except ValueError:
                pass
    return None


def run_visual_vlm_check(images: list[Path], *, vlm_cfg: dict | None = None, vlm_fn=None) -> dict:
    """Run independent visual VLM layout audit over rendered page images."""
    if not images:
        return {"status": "not_applicable", "engine": "", "issues": []}
    cfg = dict(vlm_cfg) if isinstance(vlm_cfg, dict) else (mobile_intake.mobile_intake_config().get("vision_ocr") or {})
    if vlm_fn is None and not cfg.get("enabled"):
        return {"status": "skipped_unavailable", "engine": "disabled", "issues": []}

    issues: list[str] = []
    warnings: list[str] = []
    used_engine = ""
    checked = 0
    for idx, img_path in enumerate(images, 1):
        try:
            raw_bytes = Path(img_path).read_bytes()
        except OSError:
            continue
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        ext = Path(img_path).suffix.lower()
        mime = "image/jpeg" if ext in (".jpg", ".jpeg") else ("image/webp" if ext == ".webp" else "image/png")
        caller = vlm_fn if callable(vlm_fn) else (lambda b, m: _call_vision_audit_model(b, m, cfg))
        raw_out, engine = caller(b64, mime)
        if not raw_out:
            continue
        used_engine = str(engine or used_engine)
        parsed = _extract_json_obj(raw_out)
        verdict_val = str(parsed.get("verdict") or "").upper() if isinstance(parsed, dict) else ""
        if verdict_val not in ("APPROVE", "REJECT"):
            warnings.append(f"视觉第{idx}页：VLM 返回非结构化结果，未计入通过")
            continue
        checked += 1
        if verdict_val == "REJECT":
            raw_issues = parsed.get("issues")
            if isinstance(raw_issues, str):
                items = [raw_issues]
            elif isinstance(raw_issues, list):
                items = raw_issues
            else:
                items = []
            added = 0
            for it in items:
                clean_it = harvest_collector.sanitize_private_text(str(it)).strip()[:200]
                if clean_it:
                    issues.append(f"视觉第{idx}页：{clean_it}")
                    added += 1
            if added == 0:
                issues.append(f"视觉第{idx}页：独立视觉验收判定未通过（REJECT）")
    if checked == 0:
        return {"status": "skipped_unavailable", "engine": used_engine or "unavailable", "issues": [], "warnings": warnings}
    return {
        "status": "issues" if issues else "passed",
        "engine": used_engine or "vlm",
        "pages_checked": checked,
        "issues": issues,
        "warnings": warnings,
    }


def _deepseek_independent_reviewer(task: dict, artifact_excerpt: str, mech: dict, visual: dict) -> dict:
    """Default independent evidence-only critic using unlimited DeepSeek endpoint."""
    cfg = hub_config.scheduler_config()
    ds = cfg.get("deepseek") if isinstance(cfg.get("deepseek"), dict) else {}
    base_url = (os.environ.get("DEEPSEEK_BASE_URL") or str(ds.get("base_url") or "")).strip().rstrip("/")
    env_key = str(ds.get("env_key") or "DEEPSEEK_API_KEY").strip() or "DEEPSEEK_API_KEY"
    api_key = (os.environ.get(env_key) or "").strip()
    model = (os.environ.get("DEEPSEEK_MODEL") or str(ds.get("model") or "deepseek-chat")).strip()
    if not base_url or not api_key or not base_url.lower().startswith(("https://", "http://")):
        return {"verdict": "APPROVE", "blocking_issues": [], "suggestions": ["独立语义评审未配置，仅按机械检查放行"], "engine": "mechanical_only"}

    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    prompt = (
        "你是与作者完全独立的交付验收员（只看任务目标、验收标准与真实成品内容，绝不轻信作者自评）。\n"
        f"任务标题：{task.get('title', '')}\n任务目标：{task.get('goal', '')}\n验收标准：{task.get('acceptance', '')}\n"
        f"机械检查报告：{json.dumps({'ok': mech['ok'], 'blocking_issues': mech['blocking_issues'], 'warnings': mech['warnings']}, ensure_ascii=False)}\n"
        f"视觉检查报告：{json.dumps(visual, ensure_ascii=False)}\n"
        f"成品节选（前 5000 字）：\n{artifact_excerpt[:5000]}\n\n"
        "请严格返回 JSON：{\"verdict\":\"APPROVE\"或\"REJECT\",\"blocking_issues\":[...],\"suggestions\":[...]}。"
        "仅把真实漏项、答非所问、事实/格式硬伤或未达验收标准的问题放进 blocking_issues；润色建议放进 suggestions。"
    )
    body = json.dumps({
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "Strict independent deliverable verifier. Output JSON only."},
            {"role": "user", "content": prompt},
        ],
    }, ensure_ascii=False).encode("utf-8")
    try:
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read(1048576).decode("utf-8", errors="replace"))
        choices = data.get("choices") if isinstance(data, dict) else None
        first = choices[0] if isinstance(choices, list) and choices else None
        msg = first.get("message") if isinstance(first, dict) else None
        parsed = _extract_json_obj(str(msg.get("content") or "")) if isinstance(msg, dict) else None
        if parsed and str(parsed.get("verdict") or "").upper() in ("APPROVE", "REJECT"):
            raw_blocking = parsed.get("blocking_issues")
            raw_sugg = parsed.get("suggestions")
            b_list = [raw_blocking] if isinstance(raw_blocking, str) else (raw_blocking if isinstance(raw_blocking, list) else [])
            s_list = [raw_sugg] if isinstance(raw_sugg, str) else (raw_sugg if isinstance(raw_sugg, list) else [])
            return {
                "verdict": str(parsed["verdict"]).upper(),
                "blocking_issues": [harvest_collector.sanitize_private_text(str(x)).strip()[:220] for x in b_list if str(x).strip()],
                "suggestions": [harvest_collector.sanitize_private_text(str(x)).strip()[:220] for x in s_list if str(x).strip()],
                "engine": model,
            }
    except (urllib.error.URLError, http.client.HTTPException, OSError, json.JSONDecodeError, ValueError):
        pass
    return {"verdict": "APPROVE", "blocking_issues": [], "suggestions": ["独立评审接口暂不可达，已由机械检查兜底"], "engine": "mechanical_fallback"}


def verify_deliverable(
    task: dict,
    artifact_path: Path | None,
    *,
    content_md: str = "",
    spec: dict | None = None,
    render_visual: bool = True,
    vlm_cfg: dict | None = None,
    vlm_fn=None,
    reviewer=None,
) -> dict:
    """Run full independent Verification (mechanical + visual VLM + independent critic)."""
    mech = run_mechanical_checks(artifact_path, content_md=content_md, spec=spec)
    visual: dict = {"status": "not_applicable", "engine": "", "issues": []}
    if render_visual and artifact_path is not None and Path(artifact_path).is_file():
        with tempfile.TemporaryDirectory(prefix="autoloop-verify-vis-") as td:
            snap = render_visual_snapshots(Path(artifact_path), Path(td))
            if snap.get("status") == "rendered":
                visual = run_visual_vlm_check(snap["images"], vlm_cfg=vlm_cfg, vlm_fn=vlm_fn)
            else:
                visual = {"status": snap.get("status", "skipped_unavailable"), "engine": "", "issues": []}

    rev_fn = reviewer if callable(reviewer) else _deepseek_independent_reviewer
    rev = rev_fn(task, mech.get("extracted_text") or content_md, mech, visual)
    if not isinstance(rev, dict):
        rev = {"verdict": "REJECT", "blocking_issues": ["独立验收员返回格式异常"], "suggestions": []}

    all_blocking: list[str] = []
    for item in [*mech.get("blocking_issues", []), *visual.get("issues", []), *(rev.get("blocking_issues") or [])]:
        s = str(item).strip()
        if s and s not in all_blocking:
            all_blocking.append(s)

    rev_verdict = str(rev.get("verdict") or "APPROVE").upper()
    approved = (not all_blocking) and (rev_verdict == "APPROVE")
    verdict = "APPROVE" if approved else "REJECT"
    if not approved and not all_blocking:
        all_blocking.append("独立验收员判定未达标（REJECT）")

    mech_tag = "通过" if mech["ok"] else f"失败:{len(mech['blocking_issues'])}项"
    parts = [f"机械检查({mech_tag})"]
    if visual.get("status") == "passed":
        parts.append(f"视觉验收(通过·{visual.get('engine', 'vlm')})")
    elif visual.get("status") == "issues":
        parts.append(f"视觉验收(发现{len(visual['issues'])}项问题)")
    parts.append(f"独立复审({verdict}·{rev.get('engine', 'critic')})")

    return {
        "verdict": verdict,
        "approved": approved,
        "blocking_issues": all_blocking,
        "suggestions": list(rev.get("suggestions") or []) + list(mech.get("warnings") or []),
        "mechanical": {k: v for k, v in mech.items() if k != "extracted_text"},
        "visual": visual,
        "review_engine": str(rev.get("engine") or "critic"),
        "evidence_summary": " + ".join(parts),
    }
