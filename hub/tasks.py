#!/usr/bin/env python3
"""Durable local task queue and explicitly recorded owner decisions."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import uuid

import hub_config

ROOT = Path(os.environ.get('AUTOLOOP_TASK_HOME', str(hub_config.ROOT/'tasks')))
DEFAULT_REPO = hub_config.get_default_repo()
REPOSITORIES = tuple(hub_config.get_all_repos())
# 'experiment' tasks run on the GPU lane (gpu_worker.py); 'routine' tasks run on the non-code
# personal/daily lane (routine_worker.py). Neither ever blocks plan/develop workers.
KINDS = ('plan', 'develop', 'experiment', 'routine')
ROUTINE_DEFAULT_REPO = 'personal/routine'

def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()

def connect():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(ROOT/'tasks.db', timeout=20)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript('''
    CREATE TABLE IF NOT EXISTS tasks(
      id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL, acceptance TEXT NOT NULL,
      priority INTEGER NOT NULL, dependencies TEXT NOT NULL, kind TEXT NOT NULL,
      state TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
      result TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS history(
      seq INTEGER PRIMARY KEY, task TEXT NOT NULL, at TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS decisions(
      id TEXT PRIMARY KEY, scope TEXT NOT NULL, quote TEXT NOT NULL, source TEXT NOT NULL,
      expires TEXT, created TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE IF NOT EXISTS reviews(id TEXT PRIMARY KEY, pr INTEGER NOT NULL, head TEXT NOT NULL,
      body TEXT NOT NULL, url TEXT NOT NULL, state TEXT NOT NULL, updated TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS review_receipts(
      id TEXT PRIMARY KEY REFERENCES reviews(id), candidate TEXT NOT NULL, vm TEXT NOT NULL,
      summary TEXT NOT NULL, replied INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS resolved_reviews(
      comment INTEGER PRIMARY KEY, pr INTEGER NOT NULL, head TEXT NOT NULL, at TEXT NOT NULL);
    ''')
    if not any(row['name'] == 'repo' for row in db.execute('PRAGMA table_info(tasks)')):
        with db:
            db.execute('BEGIN IMMEDIATE')
            if not any(row['name'] == 'repo' for row in db.execute('PRAGMA table_info(tasks)')):
                db.execute(f"ALTER TABLE tasks ADD COLUMN repo TEXT NOT NULL DEFAULT '{DEFAULT_REPO}'")
    if not any(row['name'] == 'not_before' for row in db.execute('PRAGMA table_info(tasks)')):
        with db:
            db.execute('BEGIN IMMEDIATE')
            if not any(row['name'] == 'not_before' for row in db.execute('PRAGMA table_info(tasks)')):
                db.execute('ALTER TABLE tasks ADD COLUMN not_before TEXT')
    if not any(row['name'] == 'spec' for row in db.execute('PRAGMA table_info(tasks)')):
        with db:
            db.execute('BEGIN IMMEDIATE')
            if not any(row['name'] == 'spec' for row in db.execute('PRAGMA table_info(tasks)')):
                db.execute("ALTER TABLE tasks ADD COLUMN spec TEXT NOT NULL DEFAULT '{}'")
    migrate_reviews_repo(db)
    os.chmod(ROOT/'tasks.db', 0o600)
    return db

REVIEW_URL = re.compile(r'https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:pull|issues)/\d+')

def review_repo(url):
    """The repository an owner review row belongs to, read from its GitHub URL."""
    found = REVIEW_URL.match(url or '')
    return found[1] if found else hub_config.get_default_repo()

def migrate_reviews_repo(db):
    """Add reviews.repo so PR numbers from different repositories never share review state.

    Existing rows are backfilled from their own comment URL, not from the process default repo:
    a per-repo poller may be the first process to open the database after the upgrade.
    """
    if any(row['name'] == 'repo' for row in db.execute('PRAGMA table_info(reviews)')):
        return
    with db:
        db.execute('BEGIN IMMEDIATE')
        if any(row['name'] == 'repo' for row in db.execute('PRAGMA table_info(reviews)')):
            return
        db.execute("ALTER TABLE reviews ADD COLUMN repo TEXT NOT NULL DEFAULT ''")
        for row in db.execute('SELECT id,url FROM reviews').fetchall():
            db.execute('UPDATE reviews SET repo=? WHERE id=?', (review_repo(row['url']), row['id']))
        db.execute('CREATE INDEX IF NOT EXISTS reviews_repo_pr ON reviews(repo,pr)')

def normalize_not_before(value):
    """Return a UTC ISO-8601 time, or None. Naive times are rejected: the queue spans time zones."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('not_before must be an ISO-8601 time with a UTC offset')
    try:
        moment = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('not_before must be an ISO-8601 time with a UTC offset') from None
    if moment.tzinfo is None:
        raise ValueError('not_before needs a UTC offset, e.g. 2027-01-03T00:00:00+08:00')
    return moment.astimezone(datetime.timezone.utc).isoformat()

def retry_after(row):
    """The backoff gate an automatic requeue left in the task result, or None."""
    try:
        after = (json.loads(row['result'] or '{}').get('auto_resume') or {}).get('after')
        return datetime.datetime.fromisoformat(after) if after else None
    except (ValueError, TypeError, AttributeError, IndexError, KeyError):
        return None

def not_yet(row):
    current = datetime.datetime.now(datetime.timezone.utc)
    gate = row['not_before'] if 'not_before' in row.keys() else None
    if gate and datetime.datetime.fromisoformat(gate) > current:
        return True
    backoff = retry_after(row) if 'result' in row.keys() else None
    return bool(backoff) and backoff > current

# Transient infrastructure failures (network drops, worker restarts) return a task to the queue
# on their own, with a growing backoff, instead of parking it until someone clicks a card.
AUTO_RESUME_LIMIT = 3
AUTO_RESUME_DELAYS = (10, 30, 60)  # minutes before the 1st, 2nd and 3rd automatic resume

def requeue(db, identity, kind, summary, *, from_state='running', delay_minutes=None, limit=AUTO_RESUME_LIMIT):
    """Put a task back in the queue after a transient failure, gated by a backoff.

    Returns the ISO time the task becomes claimable again, or None when the task is no longer
    in from_state or its automatic budget is spent; the caller then hands it to the owner.
    The budget lives in the task result, so it survives requeues and resets when the task
    is handed to the owner (hand-offs write a fresh result).
    """
    with db:
        row = db.execute('SELECT state,result FROM tasks WHERE id=?', (identity,)).fetchone()
        if not row or row['state'] != from_state:
            return None
        result = json.loads(row['result'] or '{}')
        info = dict(result.get('auto_resume') or {})
        count = int(info.get('count') or 0)
        if count >= limit:
            return None
        if delay_minutes is None:
            delay_minutes = AUTO_RESUME_DELAYS[min(count, len(AUTO_RESUME_DELAYS) - 1)]
        after = (datetime.datetime.now(datetime.timezone.utc)
                 + datetime.timedelta(minutes=delay_minutes)).isoformat()
        info.update(count=count + 1, limit=limit, kind=kind, after=after)
        result['auto_resume'] = info
        note = f'{summary} 已自动排回队列，{delay_minutes} 分钟后续跑（自动续跑 {count + 1}/{limit}）。'
        result['next'] = note
        changed = db.execute("UPDATE tasks SET state='ready',result=?,error=?,updated=? WHERE id=? AND state=?",
                             (json.dumps(result, ensure_ascii=False), summary, now(), identity, from_state)).rowcount
        if changed != 1:
            return None
        db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',
                   (identity, now(), 'ready', 'Auto-resume ('+kind+'): '+note))
    write_handoff(db, identity)
    return after

def add(db, value, source='Owner submitted task'):
    for key in ('title', 'goal', 'acceptance'):
        if not isinstance(value.get(key), str) or not value[key].strip():
            raise ValueError('Required nonempty field: '+key)
    identity = value.get('id', uuid.uuid4().hex[:12])
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', identity):
        raise ValueError('Invalid task ID')
    priority = value.get('priority', 2)
    if type(priority) is not int or priority not in range(4):
        raise ValueError('Priority must be 0..3; 0 is highest')
    kind = value.get('kind', 'plan')
    if kind not in KINDS:
        raise ValueError('Kind must be plan, develop, experiment or routine')
    spec = value.get('spec', {})
    if kind == 'experiment':
        if not isinstance(spec, dict) or not isinstance(spec.get('runner'), str) or not spec['runner'].strip():
            raise ValueError('Experiment tasks need spec.runner')
    elif kind == 'routine':
        if spec is not None and not isinstance(spec, dict):
            raise ValueError('Routine task spec must be a JSON object')
    elif spec not in (None, {}):
        raise ValueError('Only experiment or routine tasks take a spec')
    spec_json = json.dumps(spec or {}, sort_keys=True)
    default_repo = ROUTINE_DEFAULT_REPO if kind == 'routine' else DEFAULT_REPO
    repo = value.get('repo', default_repo)
    enabled_repos = set(REPOSITORIES) | set(hub_config.get_all_repos())
    if kind != 'routine' and repo not in enabled_repos:
        raise ValueError('Repository is not enabled for tasks')
    if kind == 'routine' and (not isinstance(repo, str) or not repo.strip()):
        raise ValueError('Routine task repo must be a nonempty string')
    not_before = normalize_not_before(value.get('not_before'))
    dependencies = value.get('dependencies', [])
    if not isinstance(dependencies, list) or any(not isinstance(x,str) or x==identity for x in dependencies):
        raise ValueError('Invalid dependencies')
    with db:
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        if any(not db.execute('SELECT 1 FROM tasks WHERE id=?',(x,)).fetchone() for x in dependencies):
            raise ValueError('Dependencies must already exist')
        old = db.execute('SELECT * FROM tasks WHERE id=?',(identity,)).fetchone()
        if old:
            same = (old['title'],old['goal'],old['acceptance'],old['priority'],old['kind'],old['repo'],json.loads(old['dependencies']),old['spec'],old['not_before'])
            if same != (value['title'],value['goal'],value['acceptance'],priority,kind,repo,dependencies,spec_json,not_before):
                raise ValueError('Existing task differs; use a new ID')
            return identity
        db.execute('INSERT INTO tasks(id,title,goal,acceptance,priority,dependencies,kind,repo,state,created,updated,spec,not_before) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (identity,value['title'],value['goal'],value['acceptance'],priority,json.dumps(dependencies),kind,repo,'ready',now(),now(),spec_json,not_before))
        db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',(identity,now(),'ready',source))
    return identity

def claim(
    db,
    *,
    kind=None,
    accept=None,
    max_running=1,
    exclude_repos=None,
    separate_plan_lane=False,
    worker_pid=None,
    worker_slot=None,
):
    """Claim the next ready task. The experiment lane is independent of the plan/develop slots.

    max_running controls concurrent non-experiment worker slots (default 1).
    separate_plan_lane=True decouples 'plan' and 'develop' running slot checks completely
    (and prevents kind=None callers from claiming 'plan' tasks owned by plan_worker).
    worker_pid/worker_slot, if given, are persisted atomically inside the same BEGIN IMMEDIATE transaction.
    exclude_repos optionally skips repositories that already have an active worker to avoid conflicts.
    accept, if given, is called with each dependency-ready row and may skip it.
    """
    if kind is not None and kind not in KINDS:
        raise ValueError('Invalid queue kind')
    effective_kind = kind
    if kind == 'experiment':
        lane = "kind='experiment'"
        slot_limit = 1
    elif kind == 'routine':
        lane = "kind='routine'"
        slot_limit = max(1, int(max_running or 1))
    elif separate_plan_lane and kind == 'plan':
        lane = "kind='plan'"
        slot_limit = 1
    elif separate_plan_lane and kind in ('develop', None):
        effective_kind = 'develop'
        lane = "kind='develop'"
        slot_limit = max(1, int(max_running or 1))
    else:
        lane = "kind NOT IN ('experiment', 'routine')"
        slot_limit = max(1, int(max_running or 1))
    blocked_repos = set(exclude_repos or ())
    db.execute('BEGIN IMMEDIATE')
    try:
        running_rows = db.execute(f"SELECT id, repo FROM tasks WHERE state='running' AND {lane}").fetchall()
        if len(running_rows) >= slot_limit:
            db.commit()
            return None
        active_repos = {r['repo'] for r in running_rows}
        candidates = db.execute(
            f"SELECT * FROM tasks WHERE state='ready' AND {lane} AND (? IS NULL OR kind=?) ORDER BY priority,created,id",
            (effective_kind, effective_kind),
        ).fetchall()
        for row in candidates:
            if not_yet(row):
                continue
            if row['repo'] in blocked_repos:
                continue
            if kind != 'routine' and slot_limit > 1 and row['repo'] in active_repos and not hub_config.allow_same_repo_parallel(row['repo']):
                continue
            deps = [db.execute('SELECT state FROM tasks WHERE id=?',(x,)).fetchone()[0] for x in json.loads(row['dependencies'])]
            if any(x!='done' for x in deps):
                continue
            if accept is not None and not accept(row):
                continue
            if worker_pid is not None or worker_slot is not None:
                try:
                    cur_res = json.loads(row['result'] or '{}')
                except json.JSONDecodeError:
                    cur_res = {}
                if not isinstance(cur_res, dict):
                    cur_res = {}
                if worker_pid is not None:
                    cur_res['worker_pid'] = int(worker_pid)
                if worker_slot is not None:
                    cur_res['worker_slot'] = int(worker_slot)
                res_json = json.dumps(cur_res, ensure_ascii=False)
                db.execute(
                    "UPDATE tasks SET state='running',result=?,updated=?,error='',attempts=attempts+1 WHERE id=?",
                    (res_json, now(), row['id']),
                )
            else:
                db.execute("UPDATE tasks SET state='running',updated=?,error='',attempts=attempts+1 WHERE id=?",(now(),row['id']))
            detail = 'Worker claimed '+effective_kind+' task' if effective_kind else 'Worker claimed task'
            db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',(row['id'],now(),'running',detail))
            db.commit()
            claimed = dict(row)
            if worker_pid is not None or worker_slot is not None:
                claimed['result'] = res_json
            return claimed
        db.commit()
        return None
    except BaseException:
        db.rollback()
        raise

def set_not_before(db, identity, when, *, actor='owner', reason='', decision_id=None):
    """Gate a queued task until a date (e.g. a code freeze). Running or finished tasks are not changed.

    Clearing not_before on a final task requires an active owner decision_id.
    """
    gate = normalize_not_before(when)
    if gate is None and 'final' in identity.lower():
        if not decision_id:
            raise ValueError('Clearing not_before on a final task requires an active owner decision_id')
        row = db.execute("SELECT id FROM decisions WHERE id=? AND active=1", (decision_id,)).fetchone()
        if row is None:
            raise ValueError(f'Unknown or inactive owner decision_id: {decision_id}')
    with db:
        changed = db.execute("UPDATE tasks SET not_before=?,updated=? WHERE id=? AND state IN ('ready','blocked')",
                             (gate,now(),identity)).rowcount
        if changed != 1:
            raise ValueError('Only a ready or blocked task can be gated')
        detail = f'not_before {(gate or "cleared")} by={actor}'
        if decision_id:
            detail += f' decision={decision_id}'
        if reason:
            detail += f' reason={reason}'
        db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',
                   (identity,now(),db.execute('SELECT state FROM tasks WHERE id=?',(identity,)).fetchone()[0], detail))
    return gate

def finish(db, identity, state, result, error=''):
    if state not in ('done','review','blocked','cancelled'):
        raise ValueError('Invalid final state')
    with db:
        changed = db.execute("UPDATE tasks SET state=?,result=?,error=?,updated=? WHERE id=? AND state='running'",
                            (state,json.dumps(result,ensure_ascii=False),error,now(),identity)).rowcount
        if changed!=1:
            raise RuntimeError('Task no longer running')
        db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',
                   (identity,now(),state,json.dumps({'result':result,'error':error},ensure_ascii=False)))
    write_handoff(db, identity)


def accept(db, identity, detail='Auto-accepted'):
    row = db.execute('SELECT * FROM tasks WHERE id=?', (identity,)).fetchone()
    if not row:
        raise ValueError('Unknown task')
    if row['state'] != 'review':
        raise ValueError('Action not allowed in current state')
    with db:
        changed = db.execute(
            "UPDATE tasks SET state='done',updated=? WHERE id=? AND state='review'",
            (now(), identity),
        ).rowcount
        if changed != 1:
            raise ValueError('Task state changed; refresh before retrying')
        db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',
                   (identity, now(), 'done', detail))
    write_handoff(db, identity)
    return 'done'

def write_handoff(db, identity):
    row=db.execute('SELECT * FROM tasks WHERE id=?',(identity,)).fetchone()
    state=row['state'];result=json.loads(row['result']);error=row['error']
    folder=ROOT/'handoffs'
    folder.mkdir(exist_ok=True)
    p=folder/(identity+'.json')
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder, delete=False) as temporary:
        json.dump({'id':identity,'repo':row['repo'],'state':state,'at':row['updated'],'result':result,'error':error},
                  temporary,ensure_ascii=False,indent=2)
        temporary.write('\n')
    Path(temporary.name).replace(p)

def decisions(db, scope):
    return [dict(x) for x in db.execute('SELECT * FROM decisions WHERE active=1 AND scope IN (?,?) AND (expires IS NULL OR expires>?)',('*',scope,now()))]

FOLLOWUP_SCOPE = DEFAULT_REPO
FOLLOWUP_POLICY = '允许为此项目的本人任务自动加入一项后续只读分析，等前置任务验收后领取。'

def followup_policy(db):
    return any(row['scope']==FOLLOWUP_SCOPE and row['id'].startswith('followup-feishu-')
               and row['quote']==FOLLOWUP_POLICY for row in decisions(db,FOLLOWUP_SCOPE))

def enqueue_followup(db, parent, card=None, use_policy=False):
    with db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT * FROM tasks WHERE id=?',(parent,)).fetchone()
        if not row or row['repo']!=FOLLOWUP_SCOPE or parent.startswith('followup-') or row['state'] not in ('review','done'):
            raise ValueError('This task has no available follow-up')
        proposal=json.loads(row['result']).get('proposal')
        if not proposal or (use_policy and not followup_policy(db)):
            raise ValueError('Follow-up proposal or authorization is missing')
        source='Owner accepted follow-up from '+parent
        if card is not None:
            db.execute('INSERT OR IGNORE INTO decisions VALUES(?,?,?,?,?,?,1)',
                       ('followup-feishu-'+str(card),FOLLOWUP_SCOPE,FOLLOWUP_POLICY,
                        '飞书决定卡 #'+str(card),None,now()))
        if use_policy:
            source='Recorded owner decision for follow-up from '+parent
        identity='followup-'+hashlib.sha256(parent.encode()).hexdigest()[:20]
        return add(db,{**proposal,'id':identity,'kind':'plan','repo':row['repo'],
                       'dependencies':[parent],'priority':row['priority']},source)

PLAN_IMPACT_LEVELS = ('none', 'minor', 'major')
PLAN_IMPACT_RE = re.compile(r'^\s*PLAN_IMPACT\s*:\s*(none|minor|major)(?:\s*[|:\-]\s*(.*))?$', re.I)


def normalize_plan_impact(raw):
    if isinstance(raw, dict):
        level = str(raw.get('level') or 'none').strip().lower()
        reason = str(raw.get('reason') or '').strip()[:300]
    elif isinstance(raw, str):
        return parse_plan_impact(raw)
    else:
        level, reason = 'none', ''
    if level not in PLAN_IMPACT_LEVELS:
        level = 'none'
    return {'level': level, 'reason': reason}


def parse_plan_impact(text):
    if not isinstance(text, str):
        return {'level': 'none', 'reason': ''}
    for line in reversed(text.splitlines()):
        m = PLAN_IMPACT_RE.match(line.strip())
        if m:
            return {'level': m.group(1).lower(), 'reason': (m.group(2) or '').strip()[:300]}
    return {'level': 'none', 'reason': ''}


def apply_plan_impact(db, task_id, plan_impact):
    """Pause dependent ready downstream tasks when an upstream task reports major plan_impact."""
    impact = normalize_plan_impact(plan_impact)
    if impact['level'] != 'major':
        return []
    reason = impact['reason'] or 'Upstream execution invalidated original plan assumptions.'
    paused = []
    with db:
        db.execute('BEGIN IMMEDIATE')
        rows = [dict(r) for r in db.execute('SELECT id, state, dependencies FROM tasks WHERE state=?', ('ready',))]
        affected = {task_id}
        changed = True
        while changed:
            changed = False
            for r in rows:
                if r['id'] in affected:
                    continue
                deps = set(json.loads(r['dependencies'] or '[]'))
                if deps & affected:
                    affected.add(r['id'])
                    paused.append(r['id'])
                    changed = True
        ts = now()
        msg = f'Re-plan Gate: upstream {task_id} reported major plan_impact ({reason}); paused pending Delta Re-plan.'
        for tid in paused:
            db.execute('UPDATE tasks SET state=?, error=?, updated=? WHERE id=? AND state=?',
                       ('blocked', msg, ts, tid, 'ready'))
            db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',
                       (tid, ts, 'blocked', msg))
    for tid in paused:
        write_handoff(db, tid)
    return sorted(paused)


def replan_gate_prefix(task_id):
    return f'Re-plan Gate: upstream {task_id} '


def resume_downstream(db, task_id, source='Owner action: resume-downstream'):
    """Return tasks paused by an upstream major plan_impact to the queue (keep-plan decision)."""
    resumed = []
    with db:
        db.execute('BEGIN IMMEDIATE')
        prefix = replan_gate_prefix(task_id)
        for row in db.execute("SELECT id,error FROM tasks WHERE state='blocked'").fetchall():
            if not (row['error'] or '').startswith(prefix):
                continue
            if db.execute("UPDATE tasks SET state='ready',error='',updated=? WHERE id=? AND state='blocked'",
                          (now(), row['id'])).rowcount:
                db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',
                           (row['id'], now(), 'ready', source + ' (upstream ' + task_id + ')'))
                resumed.append(row['id'])
    for tid in resumed:
        write_handoff(db, tid)
    return sorted(resumed)


def build_replan_brief(db, task_id):
    """Build a compact neutral Delta Brief for parallel Claude + Gemini re-planning."""
    row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
    if not row:
        raise ValueError('Unknown task: ' + str(task_id))
    res = json.loads(row['result'] or '{}')
    impact = normalize_plan_impact(res.get('plan_impact'))
    downstream = []
    for r in db.execute('SELECT id, title, state, dependencies FROM tasks ORDER BY priority, created'):
        deps = json.loads(r['dependencies'] or '[]')
        if task_id in deps:
            downstream.append(f"- `{r['id']}` ({r['state']}): {r['title']}")
    lines = [
        f"# Delta Re-plan Brief: `{row['id']}`",
        f"- **Repository**: `{row['repo']}`",
        f"- **Task**: {row['title']} (`state={row['state']}`)",
        f"- **Plan Impact**: `{impact['level']}` — {impact['reason'] or 'N/A'}",
    ]
    if res.get('pr'):
        lines.append(f"- **PR**: {res['pr']}")
    if res.get('head'):
        lines.append(f"- **Head SHA**: `{res['head']}`")
    lines.extend([
        "",
        "## Original Goal & Acceptance",
        row['goal'],
        "",
        f"Acceptance: {row['acceptance']}",
        "",
        "## Execution Outcome",
        res.get('completed') or row['error'] or '(see task handoff)',
        "",
        "## Dependent Downstream Tasks",
        *(downstream or ['- (none)']),
        "",
        "## Required Delta Re-plan Output (Keep / Change / Drop-or-Add)",
        "1. What assumptions from the original plan still hold?",
        "2. Which downstream tasks or acceptance criteria must change?",
        "3. What should be dropped, added, or escalated for owner approval?",
    ])
    return '\n'.join(lines) + '\n'


def main():
    p=argparse.ArgumentParser()
    sub=p.add_subparsers(dest='action',required=True)
    sub.add_parser('list')
    a=sub.add_parser('add');a.add_argument('file',help='JSON task file, or - for stdin')
    a=sub.add_parser('retry');a.add_argument('id')
    a=sub.add_parser('accept');a.add_argument('id')
    a=sub.add_parser('cancel');a.add_argument('id')
    a=sub.add_parser('decision');a.add_argument('file',help='Owner decision JSON with id, scope, quote, source, optional expires')
    a=sub.add_parser('revoke');a.add_argument('id')
    a=sub.add_parser('recover');a.add_argument('id',help='Mark an interrupted running task blocked after inspecting its workspace')
    a=sub.add_parser('reprioritize');a.add_argument('id');a.add_argument('priority',type=int,choices=range(4))
    a=sub.add_parser('not-before');a.add_argument('id');a.add_argument('when',help='ISO-8601 time with UTC offset, or "none" to clear')
    a=sub.add_parser('replan-brief');a.add_argument('id',help='Print a neutral Delta Brief for parallel re-planning')
    a=sub.add_parser('resume-downstream');a.add_argument('id',help='Requeue tasks paused by this upstream task\'s major plan_impact')
    args=p.parse_args();db=connect()
    if args.action=='list':
        print(json.dumps([dict(x) for x in db.execute('SELECT * FROM tasks ORDER BY priority,created')],ensure_ascii=False,indent=2))
    elif args.action=='replan-brief':
        print(build_replan_brief(db, args.id), end='')
    elif args.action=='resume-downstream':
        print(json.dumps(resume_downstream(db, args.id)))
    elif args.action=='add':
        v=json.loads(sys.stdin.read() if args.file=='-' else Path(args.file).read_text(encoding='utf-8'));print(add(db,v))
    elif args.action=='decision':
        v=json.loads(Path(args.file).read_text(encoding='utf-8'))
        for k in ('id','scope','quote','source'):
            if not isinstance(v.get(k),str) or not v[k].strip():raise ValueError('Missing '+k)
        expires=v.get('expires')
        if expires:expires=datetime.datetime.fromisoformat(expires).astimezone(datetime.timezone.utc).isoformat()
        with db:
            db.execute('INSERT INTO decisions VALUES(?,?,?,?,?,?,1)',(v['id'],v['scope'],v['quote'],v['source'],expires,now()))
        print(v['id'])
    elif args.action=='not-before':
        print(set_not_before(db,args.id,None if args.when.lower()=='none' else args.when) or 'none')
    elif args.action=='reprioritize':
        with db:
            if db.execute('UPDATE tasks SET priority=?,updated=? WHERE id=?',(args.priority,now(),args.id)).rowcount!=1:
                raise ValueError('Unknown task')
            db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',
                       (args.id,now(),db.execute('SELECT state FROM tasks WHERE id=?',(args.id,)).fetchone()[0],
                        'Owner action: priority '+str(args.priority)))
        print(args.priority)
    elif args.action=='revoke':
        with db:db.execute('UPDATE decisions SET active=0 WHERE id=?',(args.id,))
    elif args.action=='accept':
        print(accept(db, args.id, detail='Owner action: accept'))
    else:
        row=db.execute('SELECT * FROM tasks WHERE id=?',(args.id,)).fetchone()
        if not row:raise ValueError('Unknown task')
        allowed={'retry':('blocked',),'cancel':('ready','blocked','review'),'recover':('running',)}
        if row['state'] not in allowed[args.action]:raise ValueError('Action not allowed in current state')
        state={'retry':'ready','cancel':'cancelled','recover':'blocked'}[args.action]
        with db:
            changed=db.execute('UPDATE tasks SET state=?,updated=? WHERE id=? AND state=?',
                               (state,now(),args.id,row['state'])).rowcount
            if changed!=1:raise ValueError('Task state changed; refresh before retrying')
            db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',(args.id,now(),state,'Owner action: '+args.action))
        write_handoff(db,args.id)
        print(state)

if __name__=='__main__':
    main()
