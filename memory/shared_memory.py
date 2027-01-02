"""Install and read versioned, owner-maintained Autoloop memory."""
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

HOME = Path.home()
ROOT = Path(os.environ.get('AUTOLOOP_HUB_HOME') or (HOME / '.agent-autoloop')).expanduser()
CACHE = ROOT/'memory/current.json'
def _load_project_map():
    cfg_path = ROOT / 'hub-config.json'
    mapping = {}
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            for repo_name, pol in (cfg.get('repos') or {}).items():
                doc = (pol or {}).get('memory_doc', '')
                if doc:
                    mapping[repo_name] = Path(doc).stem
        except (OSError, json.JSONDecodeError):
            pass
    return mapping


PROJECTS = _load_project_map()
CORE_DOCUMENTS = ('profile', 'resources')
META_DOCUMENTS = ('profile', 'resources', 'workflow')
DOC_NAME = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
BASE_DOCUMENTS = tuple(dict.fromkeys((*CORE_DOCUMENTS, *PROJECTS.values())))
DOCUMENTS = BASE_DOCUMENTS + ('workflow',)
START = '<!-- autoloop-shared-memory:start -->'
END = '<!-- autoloop-shared-memory:end -->'
SECRET = re.compile(
    r'-----BEGIN [^-]*PRIVATE KEY-----'
    r'|\b(?:gh[pousr]_|github_pat_|sk-ant-|sk-proj-)\S+'
    r'|Authorization:\s*Bearer\s+\S+'
    r'|open\.(?:feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook/\S+',
    re.I,
)


def atomic(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        staged = Path(file.name)
        file.write(data)
    try:
        if path.exists():
            staged.chmod(path.stat().st_mode & 0o777)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode()


def read():
    return json.loads(CACHE.read_bytes())


def ordered_document_names(names):
    seen = set(names)
    missing = [name for name in CORE_DOCUMENTS if name not in seen]
    if missing:
        raise ValueError(f"Missing required shared-memory documents: {', '.join(missing)}")
    invalid = [name for name in seen if not isinstance(name, str) or not DOC_NAME.match(name)]
    if invalid:
        raise ValueError(f"Invalid shared-memory document names: {', '.join(map(str, sorted(invalid)))}")
    projects = sorted(name for name in seen if name not in META_DOCUMENTS)
    ordered = list(CORE_DOCUMENTS) + projects
    if 'workflow' in seen:
        ordered.append('workflow')
    return tuple(ordered)


def compile_source(folder):
    folder = Path(folder)
    stems = [path.stem for path in folder.glob('*.md') if path.is_file()]
    names = ordered_document_names(stems)
    docs = {name: (folder/(name+'.md')).read_text(encoding='utf-8').strip() for name in names}
    if any(not text or SECRET.search(text) or START in text or END in text for text in docs.values()):
        raise ValueError('A memory document is empty or contains protected material')
    revision = hashlib.sha256(encode(docs)).hexdigest()[:16]
    try:
        old = read()
        if isinstance(old, dict) and old.get('revision') == revision:
            return old
    except (FileNotFoundError, json.JSONDecodeError, KeyError, TypeError):
        pass
    return {'revision': revision, 'published_at': datetime.now(timezone.utc).isoformat(), 'documents': docs}


def managed_text(existing, section):
    pattern = re.compile(re.escape(START)+r'[\s\S]*?'+re.escape(END))
    matches = list(pattern.finditer(existing))
    if existing.count(START) != len(matches) or existing.count(END) != len(matches) or len(matches) > 1:
        raise ValueError('Unpaired shared-memory markers')
    block = START+'\n'+section+'\n'+END
    if matches:
        return pattern.sub(lambda _: block, existing)
    return existing+('\n\n' if existing and not existing.endswith('\n\n') else '')+block+'\n'


def section(bundle):
    return (f"# Autoloop 共享记忆 · {bundle['revision']}\n\n"+bundle['documents']['profile']
            +"\n\n机器与项目资料保存在用户目录下的 `.agent-autoloop/memory/current.json`。"
             "有权限且任务相关时，只读取 documents 中对应的资料。"
             "机器与 SSH 查 resources，项目查已确认仓库对应条目。"
             "中台机制与 Agent 工作流查 documents.workflow，也可读取用户目录下的 "
             "`.agent-autoloop/docs/agent-workflow.md`。任务范围和当前可验证事实优先。")


def validate_bundle(bundle):
    if not isinstance(bundle, dict):
        raise ValueError('Invalid shared-memory bundle')
    docs = bundle.get('documents')
    if not isinstance(docs, dict):
        raise ValueError('Invalid shared-memory bundle')
    ordered_document_names(docs.keys())
    if any(not isinstance(text, str) or not text.strip() for text in docs.values()):
        raise ValueError('Invalid shared-memory bundle')
    if hashlib.sha256(encode(docs)).hexdigest()[:16] != bundle.get('revision'):
        raise ValueError('Invalid shared-memory bundle')


def install(bundle):
    validate_bundle(bundle)
    try:
        current = read()
        if isinstance(current, dict) and str(current.get('published_at') or '') > bundle['published_at']:
            return current['revision']
    except (FileNotFoundError, json.JSONDecodeError, KeyError, TypeError):
        pass
    codex_home = Path(os.environ.get('CODEX_HOME', HOME/'.codex'))
    codex_override = codex_home/'AGENTS.override.md'
    files = (
        codex_override if codex_override.is_file() else codex_home/'AGENTS.md',
        HOME/'.claude/CLAUDE.md',
        Path(os.environ.get('DSH_HOME', HOME/'.dsh'))/'AGENTS.md',
        ROOT/'dsh/AGENTS.md',
    )
    updates = {}
    for path in files:
        old = path.read_bytes().decode('utf-8') if path.exists() else ''
        updates[path] = managed_text(old,section(bundle)).encode()
    if 'workflow' in bundle['documents']:
        updates[ROOT/'docs/agent-workflow.md'] = (bundle['documents']['workflow']+'\n').encode()
    atomic(CACHE,encode(bundle)+b'\n')
    for path, data in updates.items():
        if not path.exists() or path.read_bytes() != data:
            atomic(path,data)
    return bundle['revision']


def _resolve_project_doc(repo, docs):
    if not repo:
        return None
    mapped = PROJECTS.get(repo)
    if mapped and mapped in docs:
        return mapped
    short = repo.rsplit('/', 1)[-1].lower()
    for name in docs:
        if name not in META_DOCUMENTS and name.lower() == short:
            return name
    return None


def prompt(repo=None, resources=False):
    """Return only the requested slice. Never treat memory as authorization."""
    try:
        bundle = read()
        docs = bundle['documents']
        names = ['profile']
        doc_name = _resolve_project_doc(repo, docs)
        if doc_name:
            names.append(doc_name)
        if resources:
            names.append('resources')
        return ('\n\n中台共享资料 '+bundle['revision']+'（只在本轮授权内参考）\n\n'
                +'\n\n'.join(docs[name] for name in names))
    except (OSError, KeyError, ValueError):
        return ''


def requested_prompt(text, include_profile=False):
    scope = text.lower()
    try:
        docs = read()['documents']
    except (OSError, KeyError, ValueError):
        docs = {}
    matched_docs = []
    for repo, doc_name in PROJECTS.items():
        if repo.lower() in scope and doc_name in docs and doc_name not in matched_docs:
            matched_docs.append(doc_name)
    for name in docs:
        if name in META_DOCUMENTS or name == 'project' or name in matched_docs:
            continue
        if re.search(rf'(?<![a-z0-9_-]){re.escape(name.lower())}(?![a-z0-9_-])', scope):
            matched_docs.append(name)
    cleaned_scope = re.sub(r'机器学习|机器人', '', scope)
    resources = any(term in cleaned_scope for term in ('ssh', '机器', '工位机', '资源清单', 'windows', 'tailscale', '远程'))
    if not matched_docs and not resources and not include_profile:
        return ''
    return prompt(matched_docs[0] if len(matched_docs)==1 else None, resources=resources)


if __name__ == '__main__':
    if len(sys.argv)==3 and sys.argv[1]=='install':
        data = json.loads(base64.b64decode(sys.argv[2],validate=True))
        print('共享记忆已同步 '+install(data))
    elif len(sys.argv)==2 and sys.argv[1]=='revision':
        print(read()['revision'])
    elif len(sys.argv)==2 and sys.argv[1]=='requested':
        sys.stdout.write(requested_prompt(sys.stdin.read()))
    else:
        raise SystemExit('Use install <bundle>, revision or requested')
