"""Read-only projection for the private execution monitor."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
import time

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        SHANGHAI = ZoneInfo('Asia/Shanghai')
    except ZoneInfoNotFoundError:
        SHANGHAI = timezone(timedelta(hours=8))
except Exception:
    SHANGHAI = timezone(timedelta(hours=8))

import hub_config
import quotas
import tasks
import telemetry

HOME = hub_config.ROOT


def hub_usage(now, today):
    rules = json.loads((HOME/'rules.json').read_text(encoding='utf-8'))['agents']
    since = lambda stamp: datetime.fromtimestamp(stamp,timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
    path = (HOME/'hub.db').as_uri()+'?mode=ro'
    sql = """
        SELECT agent, COUNT(*) AS rounds,
          SUM(usage IS NOT NULL AND (
            json_extract(usage,'$.input') IS NOT NULL OR json_extract(usage,'$.output') IS NOT NULL)) AS reported,
          SUM(json_extract(usage,'$.input')) AS input, SUM(json_extract(usage,'$.output')) AS output,
          SUM(json_extract(usage,'$.cost')) AS cost
        FROM runs WHERE finished_at >= ? GROUP BY agent
    """
    with closing(sqlite3.connect(path,uri=True,timeout=2)) as db:
        db.row_factory = sqlite3.Row
        periods = {}
        for name, stamp in [('today', today), ('week', now-7*86400)]:
            rows = []
            for row in db.execute(sql,(since(stamp),)):
                agent = rules.get(row['agent'],{})
                if row['reported'] or agent.get('use') in ('codex','claude','dsh'):
                    rows.append(dict(row,name=agent.get('name',row['agent']),
                                     configured=agent.get('model')))
            periods[name] = sorted(rows,key=lambda x:-(x['input'] or 0)-(x['output'] or 0))
        live = [dict(row) for row in db.execute("""
            SELECT id, rule, agent, state, created_at, claimed_at FROM runs
             WHERE state IN ('claimed','queued','unknown') AND agent!='task-worker' ORDER BY id DESC LIMIT 30
        """)]
        for row in live:
            agent = rules.get(row['agent'],{})
            row.update(engine=agent.get('name',row['agent']),configured=agent.get('model'))
        return periods, live


def logged_models(task_id):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',task_id):
        return []
    logs = sorted((tasks.ROOT/'work'/task_id).glob('model-*.stderr'),reverse=True)[:10]
    names = set()
    for log in logs:
        try:
            with log.open(encoding='utf-8', errors='replace') as file:
                header = file.read(4096)
            if not header.startswith('OpenAI Codex '):
                continue
            match = re.search(r'^model: ([A-Za-z0-9._-]+)$',header,re.MULTILINE)
            if match:
                names.add(match[1])
        except (OSError,UnicodeError):
            continue
    return sorted(names)


def snapshot():
    now = time.time()
    local = datetime.fromtimestamp(now,SHANGHAI)
    today = local.replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
    with closing(tasks.connect()) as queue, closing(telemetry.connect()) as db:
        work = [dict(row) for row in queue.execute("""
            SELECT id,title,repo,kind,state,attempts,created,updated,result FROM tasks
            ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'blocked' THEN 1
                         WHEN 'ready' THEN 2 WHEN 'review' THEN 3 ELSE 4 END, updated DESC LIMIT 100
        """)]
        for task in work:
            result = json.loads(task.pop('result'))
            diagnosis = result.get('diagnosis') or {}
            task.update(pr=result.get('pr'), diagnosis=diagnosis.get('summary'),
                        finding=diagnosis.get('finding'), next_step=result.get('next'))
            task['steps'] = [dict(row) for row in db.execute("""
                SELECT attempt,stage,at,model FROM (
                    SELECT id,attempt,stage,at,model FROM steps WHERE task=? ORDER BY id DESC LIMIT 30
                ) ORDER BY id
            """,(task['id'],))]
            task['models'] = [dict(row) for row in db.execute("""
                SELECT model,route,COUNT(*) AS calls, SUM(input) AS input,SUM(output) AS output
                FROM calls WHERE task=? GROUP BY model,route
            """,(task['id'],))]
            task['logged_models'] = logged_models(task['id'])
        usage = {}
        for period, stamp in [('today',today),('week',now-7*86400)]:
            usage[period] = [dict(row) for row in db.execute("""
                SELECT model,GROUP_CONCAT(DISTINCT route) AS routes,COUNT(*) AS calls,SUM(input) AS input,SUM(output) AS output,
                       SUM(input IS NOT NULL OR output IS NOT NULL) AS reported,
                       SUM(status=429) AS throttled FROM calls WHERE started >= ?
                 GROUP BY model ORDER BY model
            """,(stamp,))]
        school = dict(db.execute("""
            SELECT COUNT(*) AS requests, MIN(started) AS first, COALESCE(SUM(status=429),0) AS throttled
            FROM calls WHERE route LIKE 'school-%' AND started >= ?
        """,(now-60,)).fetchone())
        school['concurrent'] = db.execute("""
            SELECT COUNT(*) FROM calls WHERE route LIKE 'school-%' AND ended IS NULL AND started >= ?
        """,(now-900,)).fetchone()[0]
        school.update(request_limit=20,concurrent_limit=20)
        coverage = db.execute("SELECT at FROM metadata WHERE key='start'").fetchone()[0]
    try:
        agent_usage,live = hub_usage(now,today)
    except (OSError,ValueError,KeyError,sqlite3.Error):
        agent_usage,live = None,[]
    return dict(now=now,coverage=coverage,tasks=work,models=usage,school=school,
                codex=quotas.codex(),agents=agent_usage,live=live)
