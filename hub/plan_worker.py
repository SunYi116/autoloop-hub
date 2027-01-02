"""Claim and complete only planning tasks in the existing ledger."""
from contextlib import closing
import json
import os
from pathlib import Path
import subprocess

import brain_index
import gemini_bridge
import hub_config
import tasks
import telemetry

ISSUES = {
    'quota': 'Gemini 暂时没有可用额度。额度恢复后可以重试。',
    'login': 'Antigravity 需要重新登录。登录后可以重试。',
    'worker': '规划节点进程异常或离线。请确认节点在线后重试。',
    'timeout': 'Gemini 规划超过限时未返回（通常是简报过长或单次任务过大），建议拆分成 2 份短简报后重试。',
    'format': 'Gemini 的规划没有按格式返回。可以重试一次。',
    'interrupted': '上轮规划中断，任务已留在台账。确认后可以重试。',
    'input': '任务资料超过一次规划可处理的长度。请缩小范围。',
}
OUTAGES = ('quota', 'login', 'worker')
# Holds that clear on their own: requeue after this many minutes instead of waiting for a click.
# 'login' and 'timeout'/'input' still need the owner (re-login, or a smaller brief).
AUTO_RETRY_MINUTES = {'quota': 60, 'worker': 15, 'format': 0}


def ask(task, question, options, reason):
    identity = task['id']
    title = ' '.join(task['title'].split()).replace('`', '’')
    card = {'key': 'gemini-plan-'+identity, 'title': ('待你决定 · '+title)[:90],
            'text': question, 'options': options,
            'about': json.dumps({'planner': 'gemini', 'task': identity,
                                 'attempt': task['attempts'], 'reason': reason})}
    payload = json.dumps({'ask': [card]}, ensure_ascii=False).replace('`', '\\u0060')
    print(card['title']+'\n```agent-autoloop\n'+payload+'\n```')


def apply_answers(db):
    context = os.environ.get('AGENT_AUTOLOOP_CONTEXT')
    if not context:
        return
    for answer in json.loads(Path(context).read_text(encoding='utf-8')).get('answers', []):
        try:
            about = json.loads(answer.get('about') or '{}')
        except ValueError:
            continue
        if not isinstance(about, dict) or about.get('planner') != 'gemini':
            continue
        row = db.execute("SELECT * FROM tasks WHERE id=? AND kind='plan' AND state='blocked'",
                         (about.get('task'),)).fetchone()
        if not row or row['attempts'] != about.get('attempt'):
            continue
        result = json.loads(row['result'])
        choice = answer.get('choice')
        label = str(answer.get('text') or '').strip()
        choices = result.get('option_details', result.get('options', []))
        if result.get('hold') != about.get('reason'):
            continue
        if result['hold'] == 'decision':
            if not label and type(choice) is int and 0 <= choice < len(choices):
                label = choices[choice]
            if not label:
                continue
            result.setdefault('answers', []).append({'question': result['question'],
                                                     'answer': label[:1500], 'card': answer.get('card')})
            state = 'ready'
        else:
            if choice not in (0, 1):
                continue
            state = 'ready' if choice == 0 else 'cancelled'
            result.pop('auto_resume', None)  # an owner retry starts a fresh automatic budget
        with db:
            changed = db.execute("UPDATE tasks SET state=?,result=?,updated=? WHERE id=? AND state='blocked' AND attempts=?",
                                 (state, json.dumps(result, ensure_ascii=False), tasks.now(), row['id'], row['attempts'])).rowcount
            if changed:
                db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',
                           (row['id'], tasks.now(), state, 'Gemini plan card '+str(answer.get('card'))))
        if changed:
            tasks.write_handoff(db, row['id'])


RECOMMEND_HINT = {
    'timeout': '推荐先拆分或精简简报后再重试，避免再次超限。',
    'quota': '推荐等额度恢复后点重试。',
    'login': '推荐完成节点登录后点重试。',
    'worker': '推荐确认规划节点在线后点重试。',
    'format': '推荐直接重试一次（偶发格式漂移）。',
    'interrupted': '推荐直接重试续跑。',
}


def hold(db, task, reason, result):
    text = ISSUES[reason]
    rec = RECOMMEND_HINT.get(reason, '请核对后选择下一步。')
    card_body = (
        f"【仓库】{task['repo']}\n"
        f"【任务】{task['id']}（第 {task['attempts']} 次尝试）\n"
        f"【发生什么】{text}\n"
        f"【推荐方案】{rec}"
    )
    result.update(hold=reason, completed='规划尚未完成', next=text)
    tasks.finish(db, task['id'], 'blocked', result, text)
    if reason != 'input':
        first_opt = '（推荐）已调整，重试' if reason == 'timeout' else '（推荐）已准备好，重试'
        ask(task, card_body, [first_opt, '停止此任务'], reason)
    else:
        print(text)



def fetch_live_repo_state(repo):
    gh_bin = hub_config.resolve_cmd('gh', fallback='~/.local/bin/gh')
    state = {'repo': repo, 'available': False}
    try:
        main_sha = subprocess.run(
            [gh_bin, 'api', f'repos/{repo}/git/ref/heads/main', '--jq', '.object.sha'],
            capture_output=True, text=True, encoding='utf-8', timeout=8, check=True,
        ).stdout.strip()
        prs_raw = subprocess.run(
            [gh_bin, 'pr', 'list', '--repo', repo, '--state', 'open', '--limit', '10',
             '--json', 'number,title,headRefOid,isDraft,updatedAt'],
            capture_output=True, text=True, encoding='utf-8', timeout=8, check=True,
        ).stdout.strip()
        prs = json.loads(prs_raw) if prs_raw else []
        state.update(available=True, main_head=main_sha, open_prs=[
            {'number': pr['number'], 'title': pr['title'][:100], 'head': pr['headRefOid'],
             'draft': bool(pr.get('isDraft')), 'updated_at': pr.get('updatedAt')}
            for pr in prs
        ])
    except Exception:
        pass
    return state

def prompt(db, task, answers):
    handoff_path = Path(__file__).parent.parent / 'docs/gemini-planning-handoff.md'
    handoff = handoff_path.read_text(encoding='utf-8') if handoff_path.is_file() else (
        '你是独立技术规划顾问。请基于任务单、依赖摘要、实时仓库状态与已有决定输出严谨的中文规划方案，'
        '不要猜测未提供的源码或实验结果；确需本人拍板时给出 2-3 个清晰选项与推荐理由。'
    )
    spec = {key: task[key] for key in ('id', 'repo', 'title', 'goal', 'acceptance', 'priority')}
    evidence = []
    for parent in json.loads(task['dependencies']):
        row = db.execute('SELECT title,result FROM tasks WHERE id=? AND state=?', (parent, 'done')).fetchone()
        if row:
            result = json.loads(row['result'])
            evidence.append({'task': parent, 'title': row['title'],
                             'summary': str(result.get('summary') or result.get('completed') or '')[:1500]})
    decisions = [row['quote'] for row in tasks.decisions(db, task['repo'])][:12]
    live_state = fetch_live_repo_state(task['repo'])
    lessons = []
    try:
        lessons = brain_index.retrieve_relevant_lessons(
            hub_config.ROOT / 'brain',
            task['repo'],
            f"{task['title']}\n{task['goal']}",
            limit=3,
            max_chars=1600,
        )
    except Exception:
        lessons = []
    return (handoff+'\n\n本轮按以下任务单独立规划。只使用给定资料，依据不足时在报告注明；若 live_repo_state 可用，请以其中的实时 main SHA 与开放 PR head 为准，避免基于过期提交规划。'
            'report 是中文 Markdown，选项的依据与后果写在 report。确需本人拍板时，question 写一句问题，'
            'options 给 2–3 个不超过 25 字的按钮文案。'
            '优先沿用已答决定。能继续时 question 为空、options 为空，不要重复询问。\n'
            +json.dumps({'task': spec, 'dependencies': evidence, 'live_repo_state': live_state,
                         'decisions': decisions, 'relevant_lessons': lessons, 'owner_answers': answers}, ensure_ascii=False))


def auto_retry_holds(db):
    """Requeue plan tasks parked by a self-clearing hold (quota window, offline node, format drift)."""
    for row in db.execute("SELECT id,result FROM tasks WHERE kind='plan' AND state='blocked'").fetchall():
        reason = json.loads(row['result'] or '{}').get('hold')
        if reason in AUTO_RETRY_MINUTES:
            tasks.requeue(db, row['id'], reason, ISSUES[reason], from_state='blocked',
                          delay_minutes=AUTO_RETRY_MINUTES[reason])


def outage_pending(db):
    """True while an outage holds the plan lane: a blocked outage, or an outage requeue still backing off."""
    for row in db.execute("SELECT state,result FROM tasks WHERE kind='plan' AND state IN ('blocked','ready')").fetchall():
        result = json.loads(row['result'] or '{}')
        if row['state'] == 'blocked' and result.get('hold') in OUTAGES:
            return True
        if (row['state'] == 'ready' and (result.get('auto_resume') or {}).get('kind') in OUTAGES
                and tasks.not_yet(row)):
            return True
    return False


def run_queue(db):
    apply_answers(db)
    # plan_worker holds worker.lock, which every claimer shares, so any running plan task is an
    # orphan, whichever worker claimed it (a generic worker.py run writes a different history line).
    interrupted = db.execute("SELECT * FROM tasks WHERE state='running' AND kind='plan'").fetchone()
    if interrupted:
        interrupted_res = json.loads(interrupted['result'] or '{}')
        wpid = interrupted_res.get('worker_pid') if isinstance(interrupted_res, dict) else None
        if isinstance(wpid, int) and wpid != os.getpid():
            try:
                import worker as _worker_mod
                if _worker_mod.pid_alive(wpid):
                    print(f'规划任务 {interrupted["id"]} 正在由存活进程 pid={wpid} 执行，跳过误回收。')
                    return
            except Exception:
                pass
        hold(db, interrupted, 'interrupted', interrupted_res if isinstance(interrupted_res, dict) else {})
        return
    auto_retry_holds(db)
    if outage_pending(db):
        print('Gemini 规划暂候恢复，剩余任务继续排队。')
        return
    task = tasks.claim(
        db,
        kind='plan',
        separate_plan_lane=hub_config.separate_plan_lane(),
        worker_pid=os.getpid(),
    )
    if not task:
        print('没有可领取的规划任务。')
        return
    task['attempts'] += 1
    identity = task['id']
    folder = tasks.ROOT/'work'/identity
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    previous = json.loads(task['result'] or '{}')
    answers = previous.get('answers', [])
    result = {'planner': 'gemini', 'answers': answers}
    if previous.get('auto_resume'):
        # Keep the automatic-retry budget across holds, so a lasting outage ends at the owner.
        result['auto_resume'] = previous['auto_resume']
    brief = prompt(db, task, answers)
    if len(brief.encode()) > 90000:
        hold(db, task, 'input', result)
        return
    call = telemetry.start('gemini-mac-plan','Antigravity Gemini',identity)
    response = gemini_bridge.plan(identity, brief, diagnostics=folder/f'gemini-{task["attempts"]}.json')
    telemetry.finish(call, status=200 if not response.get('failure') else 429 if response['failure']=='quota' else None)
    if response.get('failure'):
        if response.get('format_reason'):
            result['format_reason'] = response['format_reason']
        hold(db, task, response['failure'], result)
        return
    report = folder/f'gemini-plan-{task["attempts"]}.md'
    report.write_text(response['report']+'\n', encoding='utf-8')
    result.update(report=str(report), summary=response['report'], completed='Gemini 规划报告已生成')
    question = response['question']
    if question:
        result.update(hold='decision', question=question, options=response['options'],
                      option_details=response.get('option_details', response['options']), next='等待本人选择。')
        tasks.finish(db, identity, 'blocked', result, question)
        ask(task, question, response['options'], 'decision')
        return
    result['next'] = '在任务台账核对规划与验收标准。'
    tasks.finish(db, identity, 'review', result)
    print('Gemini 规划报告已交到台账。')


def plan_lock_path() -> Path:
    if hub_config.separate_plan_lane():
        lock = tasks.ROOT / 'locks' / 'plan.lock'
        lock.parent.mkdir(parents=True, exist_ok=True)
        return lock
    return tasks.ROOT / 'worker.lock'


def main():
    with closing(tasks.connect()) as db, plan_lock_path().open('a+b') as lock:
        try:
            hub_config.acquire_lock(lock, blocking=False)
        except BlockingIOError:
            print('任务领取器正在运行。')
            return
        run_queue(db)


if __name__ == '__main__':
    main()
