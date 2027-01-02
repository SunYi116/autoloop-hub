#!/usr/bin/env python3
"""Cross-platform hub configuration & OS compatibility layer (Windows / macOS / Linux).

Decouples:
1. Personal repositories, scope allowlists/blocklists, high-risk review paths, and redline guards
   via ~/.agent-autoloop/hub-config.json (see configs/hub-config.example.json).
2. Operating system differences (file locking, CLI path resolution, temp directories).
"""
from __future__ import annotations
from contextlib import contextmanager
import fnmatch
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

HOME = Path.home()
ROOT = Path(os.environ.get("AUTOLOOP_HUB_HOME") or (HOME / ".agent-autoloop")).expanduser()
HUB_CONFIG_PATH = ROOT / "hub-config.json"


def load_hub_config() -> dict:
    if HUB_CONFIG_PATH.exists():
        try:
            data = json.loads(HUB_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def get_owner() -> str:
    cfg = load_hub_config()
    return os.environ.get("AUTOLOOP_GITHUB_OWNER") or cfg.get("owner") or "<your-github>"


def get_owner_id() -> int:
    env_val = os.environ.get("AUTOLOOP_OWNER_ID")
    if env_val and env_val.isdigit():
        return int(env_val)
    cfg = load_hub_config()
    try:
        return int(cfg.get("owner_id", 0))
    except (TypeError, ValueError):
        return 0


def get_default_repo() -> str:
    cfg = load_hub_config()
    return os.environ.get("AUTOLOOP_DEFAULT_REPO") or cfg.get("default_repo") or f"{get_owner()}/<your-repo>"


def get_all_repos() -> list[str]:
    cfg = load_hub_config()
    repos = list((cfg.get("repos") or {}).keys())
    default_repo = get_default_repo()
    if default_repo and default_repo not in repos:
        repos.insert(0, default_repo)
    return repos


def get_repo_policy(repo: str | None = None) -> dict:
    cfg = load_hub_config()
    target = repo or get_default_repo()
    repos = cfg.get("repos") or {}
    policy = dict(repos.get(target) or {})
    policy.setdefault("allowed_paths", ["**"])
    policy.setdefault(
        "blocked_paths",
        [".env", ".env.*", "**/.env", "**/.env.*", "*.pem", "**/*.pem", "*.key", "**/*.key", "*.pt", "**/*.pt", "*.ckpt", "**/*.ckpt", "*.safetensors", "**/*.safetensors"],
    )
    policy.setdefault("high_risk_paths", [])
    policy.setdefault("forbidden_files", [])
    policy.setdefault("pinned_files", {})
    policy.setdefault("verify_commands", [])
    policy.setdefault("sandbox_test_commands", [])
    policy.setdefault("allow_same_repo_parallel", False)
    policy.setdefault("fast_lane", {"enabled": False})
    policy.setdefault("memory_doc", "")
    policy["auto_deliver_labels"] = auto_deliver_labels(target)
    return policy


def max_parallel_workers() -> int:
    """Maximum concurrent non-experiment worker slots (default 1 for backwards compatibility; cap 6)."""
    env_val = (os.environ.get("AUTOLOOP_MAX_PARALLEL_WORKERS") or "").strip()
    raw = env_val if env_val else load_hub_config().get("max_parallel_workers", 1)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return 1
    return max(1, min(6, val))


def allow_same_repo_parallel(repo: str) -> bool:
    explicit = (load_hub_config().get("repos") or {}).get(repo) or {}
    return bool(explicit.get("allow_same_repo_parallel", False))


def sandbox_test_commands(repo: str) -> list[str]:
    """Allowlisted CPU/read-only test commands models may self-run inside an offline sandbox."""
    explicit = (load_hub_config().get("repos") or {}).get(repo) or {}
    raw = explicit.get("sandbox_test_commands")
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


def scheduler_config() -> dict:
    """Configuration for the autonomous non-coding ops-manager / scheduler_worker.py."""
    raw = load_hub_config().get("scheduler")
    cfg = dict(raw) if isinstance(raw, dict) else {}
    cfg.setdefault("enabled", False)
    cfg.setdefault("provider", "deepseek")  # deepseek (unlimited) | codex | deterministic
    cfg.setdefault("deepseek", {"base_url": "", "model": "deepseek-chat", "env_key": "DEEPSEEK_API_KEY"})
    cfg.setdefault("backlog_files", ["todos.md"])
    cfg.setdefault("auto_enqueue_repos", [])
    cfg.setdefault("proposal_only_repos", [])
    cfg.setdefault("target_queue_depth", max(2, max_parallel_workers()))
    cfg.setdefault("max_spawn_per_cycle", 2)
    cfg.setdefault("max_daily_tasks", 12)
    cfg.setdefault("cooldown_seconds", 300)
    return cfg


def feishu_chat_config() -> dict:
    """Configuration for the conversational Feishu Ops Agent (`hub/feishu_ops_chat.py`)."""
    raw = load_hub_config().get("feishu_chat")
    cfg = dict(raw) if isinstance(raw, dict) else {}
    cfg.setdefault("enabled", False)
    cfg.setdefault("lark_bin", "~/.local/bin/lark-cli-ops")
    cfg.setdefault("owner_open_ids", [])
    cfg.setdefault("provider", "deepseek")
    cfg.setdefault("max_history_turns", 12)
    cfg.setdefault("max_attachment_mb", 25)
    cfg.setdefault("attachments_dir", "inbox/attachments")
    return cfg


def brain_sync_config() -> dict:
    """Configuration for warm-tier private Git brain + skills sync (`hub/brain_sync.py`)."""
    raw = load_hub_config().get("brain_sync")
    cfg = dict(raw) if isinstance(raw, dict) else {}
    cfg.setdefault("enabled", False)
    cfg.setdefault("repo_dir", "brain-vault")
    cfg.setdefault("remote", "origin")
    cfg.setdefault("branch", "main")
    cfg.setdefault("node_tag", platform.node().split(".")[0].lower() or "hub")
    return cfg


def routine_config() -> dict:
    """Configuration for the non-coding `kind=routine` lane (`hub/routine_worker.py`)."""
    raw = load_hub_config().get("routine")
    cfg = dict(raw) if isinstance(raw, dict) else {}
    cfg.setdefault("enabled", True)
    cfg.setdefault("node_capabilities", ["linux-text"])
    cfg.setdefault("max_concurrent", 2)
    cfg.setdefault("deliverables_dir", "deliverables/routine")
    cfg.setdefault("verify_enabled", True)
    cfg.setdefault("max_verify_rounds", 2)
    cfg.setdefault("render_visual", True)
    return cfg


def repo_sync_config() -> dict:
    """Configuration for automatic GitHub account repo discovery & onboarding (`hub/repo_sync.py`)."""
    raw = load_hub_config().get("repo_sync")
    cfg = dict(raw) if isinstance(raw, dict) else {}
    cfg.setdefault("enabled", False)
    cfg.setdefault("include_private", True)
    cfg.setdefault("include_forks", False)
    cfg.setdefault("include_archived", False)
    cfg.setdefault("exclude_repos", [])
    cfg.setdefault("default_tier", "proposal_only")
    cfg.setdefault("auto_deliver_labels", False)
    cfg.setdefault("default_allowed_paths", ["src/**", "tests/**", "docs/**", "scripts/**", "configs/**", "README.md"])
    cfg.setdefault(
        "default_blocked_paths",
        [".env", ".env.*", "**/.env", "**/.env.*", "*.pem", "*.key", "*.pt", "*.ckpt", "*.safetensors"],
    )
    cfg.setdefault("inventory_path", "state/repos-inventory.json")
    return cfg


def housekeeper_config() -> dict:
    """Configuration for cross-machine storage/log housekeeping & GPU browser yield (`hub/housekeeper.py`)."""
    raw = load_hub_config().get("housekeeper")
    cfg = dict(raw) if isinstance(raw, dict) else {}
    cfg.setdefault("enabled", True)
    cfg.setdefault("syncbox_dir", str(Path.home() / "SyncBox"))
    cfg.setdefault("syncbox_downloads_ttl_days", 14)
    cfg.setdefault("syncbox_downloads_max_mb", 500)
    cfg.setdefault("incomplete_download_ttl_hours", 24)
    cfg.setdefault("stversions_ttl_days", 7)
    cfg.setdefault("work_dir_ttl_days", 3)
    cfg.setdefault("orphan_dir_ttl_days", 7)
    cfg.setdefault("keep_backups", 10)
    cfg.setdefault("log_max_mb", 20)
    cfg.setdefault("log_keep_mb", 2)
    cfg.setdefault("min_disk_free_gb", 40)
    cfg.setdefault("min_ram_avail_gb", 2.5)
    cfg.setdefault("max_swap_used_pct", 80)
    cfg.setdefault(
        "gpu_yield_services",
        ["autoloop-browser-mcp.service", "autoloop-chrome-hub.service"],
    )
    return cfg


def attention_only_feishu() -> bool:
    """When True, suppress routine FYI/merge/review-suggestion Feishu notice cards; only emit attention-needed asks."""
    env_val = (os.environ.get("AUTOLOOP_ATTENTION_ONLY_FEISHU") or "").strip().lower()
    if env_val in ("1", "true", "yes"):
        return True
    if env_val in ("0", "false", "no"):
        return False
    notif = load_hub_config().get("notifications")
    if isinstance(notif, dict) and "attention_only" in notif:
        return bool(notif["attention_only"])
    return False


def separate_plan_lane() -> bool:
    """When True, plan_worker uses its own locks/plan.lock and independent plan lane.

    Automatically enabled whenever max_parallel_workers() > 1 unless explicitly disabled,
    so parallel worker-slot locks never diverge from plan_worker's lock file.
    """
    env_val = (os.environ.get("AUTOLOOP_SEPARATE_PLAN_LANE") or "").strip().lower()
    if env_val in ("1", "true", "yes"):
        return True
    if env_val in ("0", "false", "no"):
        return False
    cfg = load_hub_config()
    if "separate_plan_lane" in cfg:
        return bool(cfg["separate_plan_lane"])
    return max_parallel_workers() > 1


def vm_repair_rounds(repo: str) -> int:
    """Max automatic Codex repair rounds after an isolated VM failure (default 2, cap 3)."""
    env_val = (os.environ.get("AUTOLOOP_VM_REPAIR_ROUNDS") or "").strip()
    if env_val:
        try:
            return max(0, min(3, int(env_val)))
        except ValueError:
            pass
    explicit = (load_hub_config().get("repos") or {}).get(repo) or {}
    raw = explicit.get("vm_repair_rounds", load_hub_config().get("vm_repair_rounds", 2))
    try:
        return max(0, min(3, int(raw)))
    except (TypeError, ValueError):
        return 2


_SANDBOX_SECRET_PREFIXES = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITHUB_PAT",
    "FEISHU_",
    "LARK_",
    "AUTOLOOP_WEBHOOK",
    "AWS_SECRET",
    "AWS_SESSION",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "DEEPSEEK_API_KEY",
    "HF_TOKEN",
    "WANDB_API_KEY",
)


def sandbox_subprocess_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build hardened env for sandboxed model execution: disable GPUs and strip unrelated secrets.

    Preserves OPENAI_API_KEY when no custom codex_provider is configured so standard Codex CLI
    API-key authentication keeps working; when a custom codex_provider is active, keeps only its env_key.
    """
    env = codex_provider_env(base_env)
    prov = get_codex_provider()
    keep_keys = {prov["env_key"]} if (prov and prov.get("env_key")) else {"OPENAI_API_KEY"}
    for key in list(env.keys()):
        if key in keep_keys:
            continue
        upper = key.upper()
        if any(upper == pref or upper.startswith(pref) for pref in _SANDBOX_SECRET_PREFIXES):
            env.pop(key, None)
    env["CUDA_VISIBLE_DEVICES"] = ""
    env["NVIDIA_VISIBLE_DEVICES"] = "none"
    return env


def vm_profile(repo: str) -> str:
    """The isolated-VM check profile for a repository (vm-ci.py --profile).

    repos[repo].vm_profile wins; otherwise the repository name, so each repo runs its own contract
    instead of silently inheriting the default repository's commands.
    """
    explicit = (load_hub_config().get("repos") or {}).get(repo) or {}
    return str(explicit.get("vm_profile") or repo.rstrip("/").split("/")[-1])


def auto_deliver_labels(repo: str) -> list[str]:
    """Labels a task PR opens with, which hand it to the delivery pipeline (review, autofix, merge gate).

    An explicit repos[repo].auto_deliver_labels wins (use [] to keep plain draft PRs). Without one,
    only the default repository opts in, so adding a repository never starts delivery on its own.
    """
    explicit = (load_hub_config().get("repos") or {}).get(repo) or {}
    if "auto_deliver_labels" in explicit:
        labels = explicit["auto_deliver_labels"]
        return [str(x) for x in labels if str(x).strip()] if isinstance(labels, list) else []
    return ["deliver", "autofix"] if repo == get_default_repo() else []


def _strip_dot_slash(path: str) -> str:
    norm = str(path or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    out = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*" and i + 1 < n and pattern[i + 1] == "*":
            if i + 2 < n and pattern[i + 2] == "/":
                out.append("(?:.*/)?")
                i += 3
            else:
                out.append(".*")
                i += 2
        elif ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def path_matches(path: str, pattern: str) -> bool:
    norm = _strip_dot_slash(path)
    pat = _strip_dot_slash(pattern)
    if not pat:
        return False
    rx = _glob_to_regex(pat)
    if rx.match(norm):
        return True
    # Also match basename for bare patterns like ".env", ".env.*", "*.pt"
    if "/" not in pat and rx.match(Path(norm).name):
        return True
    return False


def path_allowed(repo: str, path: str) -> bool:
    policy = get_repo_policy(repo)
    norm = _strip_dot_slash(path)
    if not any(path_matches(norm, rule) for rule in policy["allowed_paths"]):
        return False
    if any(path_matches(norm, rule) for rule in policy["blocked_paths"]):
        return False
    if any(path_matches(norm, rule) for rule in policy["forbidden_files"]):
        return False
    return True


def get_git_author() -> tuple[str, str]:
    cfg = load_hub_config()
    author = cfg.get("git_author") or {}
    name = (os.environ.get("AUTOLOOP_GIT_NAME") or author.get("name") or "").strip()
    email = (os.environ.get("AUTOLOOP_GIT_EMAIL") or author.get("email") or "").strip()
    if not name or not email:
        try:
            if not name:
                r = subprocess.run(["git", "config", "--global", "user.name"], capture_output=True, text=True, timeout=5)
                if r.returncode == 0 and r.stdout.strip():
                    name = r.stdout.strip()
            if not email:
                r = subprocess.run(["git", "config", "--global", "user.email"], capture_output=True, text=True, timeout=5)
                if r.returncode == 0 and r.stdout.strip():
                    email = r.stdout.strip()
        except Exception:
            pass
    if not name or not email:
        owner = get_owner()
        owner_id = get_owner_id()
        if owner and not owner.startswith("<"):
            if not name:
                name = owner
            if not email:
                email = f"{owner_id}+{owner}@users.noreply.github.com" if owner_id > 0 else f"{owner}@users.noreply.github.com"
    return name, email


def get_remote_ssh() -> str:
    cfg = load_hub_config()
    hub = cfg.get("hub") or {}
    return (
        os.environ.get("AUTOLOOP_HUB_SSH")
        or os.environ.get("AUTOLOOP_LINUX_SSH")
        or hub.get("remote_ssh")
        or ""
    )


def resolve_cmd(name: str, env_var: str | None = None, fallback: str | None = None) -> str:
    if env_var and os.environ.get(env_var):
        return os.path.expanduser(os.path.expandvars(os.environ[env_var]))
    if name == "python3":
        return sys.executable
    found = shutil.which(name)
    if found:
        return found
    if fallback:
        return os.path.expanduser(os.path.expandvars(fallback))
    return name


def temp_dir() -> Path:
    return Path(tempfile.gettempdir())


def acquire_lock(fp, blocking: bool = False) -> None:
    """Cross-platform exclusive file lock (fcntl on macOS/Linux, msvcrt on Windows).

    Raises BlockingIOError when blocking=False and the lock is already held.
    """
    if fcntl is not None:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fp, flags)
        return
    if msvcrt is not None:
        fp.seek(0)
        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
        try:
            msvcrt.locking(fp.fileno(), mode, 1)
        except OSError as exc:
            raise BlockingIOError(str(exc)) from exc


def release_lock(fp) -> None:
    if fcntl is not None:
        try:
            fcntl.flock(fp, fcntl.LOCK_UN)
        except OSError:
            pass
    elif msvcrt is not None:
        try:
            fp.seek(0)
            msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass


@contextmanager
def file_lock(path: Path, blocking: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as fp:
        acquire_lock(fp, blocking=blocking)
        try:
            yield fp
        finally:
            release_lock(fp)


def os_family() -> str:
    return platform.system().lower()


def subprocess_kwargs() -> dict:
    """Return OS-specific subprocess kwargs (suppress console window popups on Windows)."""
    if platform.system() == "Windows" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def find_codex_binary() -> str | None:
    """Resolve Codex CLI across macOS / Linux / Windows, including auto-updated Windows desktop folders."""
    found = shutil.which("codex")
    if found:
        return found
    sys_name = platform.system()
    candidates: list[Path] = []
    if sys_name == "Darwin":
        candidates.extend([
            Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
            Path("/opt/homebrew/bin/codex"),
            Path("/usr/local/bin/codex"),
        ])
    elif sys_name == "Windows":
        appdata = os.environ.get("APPDATA", "")
        localapp = os.environ.get("LOCALAPPDATA", "")
        if appdata:
            candidates.append(Path(appdata) / "npm" / "codex.cmd")
        if localapp:
            base = Path(localapp)
            candidates.append(base / "Programs" / "codex" / "codex.exe")
            # Auto-updated Windows desktop app versioned folders (pick newest mtime)
            for pattern in ("Programs/*/codex*.exe", "Programs/*/*/codex.exe", "Packages/OpenAI.*/LocalCache/Local/*/codex.exe"):
                matches = sorted(base.glob(pattern), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
                candidates.extend(matches[:3])
    candidates.extend([HOME / ".local" / "bin" / "codex", HOME / ".npm-global" / "bin" / "codex"])
    for p in candidates:
        if p.is_file():
            return str(p)
    return None


def discover_codex_models(codex_home: Path | None = None) -> list[str]:
    """Read Codex CLI's live models_cache.json and return supported model slugs ordered by priority."""
    home = codex_home or Path(os.environ.get("CODEX_HOME") or (HOME / ".codex"))
    cache = home / "models_cache.json"
    if not cache.exists():
        return []
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        return []
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    listed = [m for m in models if isinstance(m, dict) and m.get("slug") and m.get("visibility") == "list"]
    pool = listed or [m for m in models if isinstance(m, dict) and m.get("slug")]
    pool.sort(key=lambda m: (int(m.get("priority", 999)) if str(m.get("priority", "")).isdigit() else 999, str(m.get("slug"))))
    seen: list[str] = []
    for item in pool:
        slug = str(item["slug"]).strip()
        if slug and slug not in seen:
            seen.append(slug)
    return seen


def get_codex_provider() -> dict | None:
    """Return optional custom OpenAI-compatible Codex provider config from hub-config.json."""
    raw = load_hub_config().get("codex_provider")
    if isinstance(raw, dict) and str(raw.get("name") or "").strip() and str(raw.get("base_url") or "").strip():
        return raw
    return None


def codex_provider_args(provider: dict | None = None) -> list[str]:
    """Build `-c` override flags so `codex exec --ignore-user-config` routes through a configured provider."""
    cfg = provider if provider is not None else get_codex_provider()
    if not isinstance(cfg, dict):
        return []
    name = str(cfg.get("name") or "").strip()
    base_url = str(cfg.get("base_url") or "").strip()
    if not name or not base_url:
        return []
    display = str(cfg.get("display_name") or name).strip()
    wire_api = str(cfg.get("wire_api") or "responses").strip()
    env_key = str(cfg.get("env_key") or "").strip()
    args = [
        "-c", f'model_provider="{name}"',
        "-c", f'model_providers.{name}.name="{display}"',
        "-c", f'model_providers.{name}.base_url="{base_url}"',
        "-c", f'model_providers.{name}.wire_api="{wire_api}"',
    ]
    if env_key:
        args += ["-c", f'model_providers.{name}.env_key="{env_key}"']
    return args


def codex_provider_env(base_env: dict | None = None, provider: dict | None = None) -> dict:
    """Ensure the custom provider's env_key is present in child env (with ~/.config/environment.d fallback on Linux)."""
    env = dict(os.environ if base_env is None else base_env)
    cfg = provider if provider is not None else get_codex_provider()
    if not isinstance(cfg, dict):
        return env
    env_key = str(cfg.get("env_key") or "").strip()
    if env_key and not env.get(env_key):
        env_d = HOME / ".config" / "environment.d"
        if env_d.is_dir():
            for conf in sorted(env_d.glob("*.conf")):
                try:
                    for line in conf.read_text(encoding="utf-8", errors="ignore").splitlines():
                        line = line.strip()
                        if line.startswith(f"{env_key}="):
                            val = line.split("=", 1)[1].strip().strip('"').strip("'")
                            if val:
                                env[env_key] = val
                                return env
                except OSError:
                    continue
    return env


def resolve_codex_model(
    requested: str | None = None,
    *,
    codex_home: Path | None = None,
    fallback: str = "gpt-6-luna",
) -> str:
    """Resolve an active Codex model: honor custom codex_provider, else read live models_cache.json."""
    env_model = (os.environ.get("AUTOLOOP_CODEX_MODEL") or "").strip()
    provider = get_codex_provider()
    prov_model = str(provider.get("model") or "").strip() if isinstance(provider, dict) else ""
    cfg_model = str(load_hub_config().get("codex_model") or "").strip()
    raw = (requested or env_model or prov_model or cfg_model).strip()
    candidate = "" if raw.lower() == "auto" else raw
    if provider is not None:
        return candidate or fallback
    cached = discover_codex_models(codex_home)
    if candidate:
        if cached and candidate not in cached:
            return cached[0]
        return candidate
    return cached[0] if cached else fallback
