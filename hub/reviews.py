#!/usr/bin/env python3
"""Poll owner review instructions, deduplicate them, and emit bounded repair events."""
import argparse
import json
import os
import re
import subprocess
import tempfile
import hub_config
import tasks
from worker import api, command, CheckoutFailure, GH, REPO

PR_URL=re.compile(r'https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)')
COMMAND=re.compile(r'^/autoloop revise ([a-f0-9]{40})\s*\n([\s\S]+)$')
RESOLVE=re.compile(r'^/autoloop resolve ([a-f0-9]{40})$')
OWNER=hub_config.get_owner()

def instruction(item, head):
    if (item.get('user') or {}).get('login')!=OWNER:return None
    found=COMMAND.fullmatch((item.get('body') or '').strip())
    if not found or found[1]!=head:return None
    text=found[2].strip()
    if not text or len(text.encode())>7000:return None
    # A thread reply inherits the original line anchor. Its explicit SHA binds the new instruction.
    if item.get('commit_id') and item['commit_id']!=head and not item.get('in_reply_to_id'):return None
    return text

def pages(path, repo=REPO):
    for page in range(1,101):
        rows=api(path+('&' if '?' in path else '?')+f'per_page=100&page={page}',repo)
        yield from rows
        if len(rows)<100:return
    raise RuntimeError('Pagination limit reached')

def publish_receipt(row):
    number=row['pr']
    repo=row['repo']
    marker='<!-- autoloop-review:'+row['id']+' -->'
    body=('已处理审查指令 '+row['url']+'\n\n修复提交 `'+row['candidate']+'`，隔离 CPU 检查通过（'
          +row['vm']+'）。\n\n'+row['summary']+'\n\n'+marker)
    if row['id'].startswith('inline-'):
        comments=list(pages(f'pulls/{number}/comments',repo))
        original=next((c for c in comments if 'inline-'+str(c['id'])==row['id']),None)
        if original:
            root=original.get('in_reply_to_id') or original['id']
            if any(c.get('in_reply_to_id')==root and (c.get('user') or {}).get('login')==OWNER
                   and marker in (c.get('body') or '') for c in comments):
                return
            if any(c['id']==root for c in comments):
                body+='\n\n验收后可在本线程回复 `/autoloop resolve '+row['candidate']+'`。'
                command([GH,'api','--method','POST',f'repos/{repo}/pulls/{number}/comments/{root}/replies',
                         '-f','body='+body])
                return
        body+='\n\n原行内讨论已移除，这里保留处理记录。'
    if any(marker in (item.get('body') or '') and (item.get('user') or {}).get('login')==OWNER
           for item in pages(f'issues/{number}/comments',repo)):
        return
    fd, reply_name = tempfile.mkstemp(suffix='.md')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as reply:
            reply.write(body)
        command([GH,'pr','comment',str(number),'--repo',repo,'--body-file',reply_name])
    finally:
        try:
            os.unlink(reply_name)
        except OSError:
            pass

def graphql(query, **values):
    args=[GH,'api','graphql','-f','query='+query]
    for key,value in values.items():
        if value is not None:
            args.extend(['-f',key+'='+value])
    return json.loads(command(args))['data']

def resolve_threads(db, pr, comments, repo=REPO):
    number=pr['number']
    head=pr['head']['sha']
    current_receipts=db.execute('''SELECT r.id FROM reviews r JOIN review_receipts p ON p.id=r.id
                                  WHERE r.repo=? AND r.pr=? AND r.id LIKE 'inline-%' AND p.replied=1 AND p.candidate=?''',
                                (repo,number,head)).fetchall()
    if not current_receipts:
        return
    markers={'<!-- autoloop-review:'+r['id']+' -->' for r in current_receipts}
    roots={c['id']:c['node_id'] for c in comments if not c.get('in_reply_to_id')}
    for item in comments:
        found=RESOLVE.fullmatch((item.get('body') or '').strip())
        root=item.get('in_reply_to_id')
        if not found or found[1]!=head or root not in roots or (item.get('user') or {}).get('login')!=OWNER:
            continue
        if db.execute('SELECT 1 FROM resolved_reviews WHERE comment=?',(item['id'],)).fetchone():
            continue
        if not any(c.get('in_reply_to_id')==root and (c.get('user') or {}).get('login')==OWNER
                   and any(marker in (c.get('body') or '') for marker in markers) for c in comments):
            continue
        cursor=None
        for _ in range(100):
            live=graphql('''query($pr:ID!,$after:String){node(id:$pr){... on PullRequest {
                headRefOid state baseRefName isCrossRepository reviewThreads(first:50,after:$after){
                nodes{id isResolved viewerCanResolve comments(first:1){nodes{id}}}
                pageInfo{hasNextPage endCursor}}}}}''',pr=pr['node_id'],after=cursor)['node']
            if not live or live['headRefOid']!=head or live['state']!='OPEN' or live['baseRefName']!='main' or live['isCrossRepository']:
                break
            page=live['reviewThreads']
            thread=next((t for t in page['nodes'] if t['comments']['nodes']==[{'id':roots[root]}]),None)
            if not thread:
                if not page['pageInfo']['hasNextPage']:break
                cursor=page['pageInfo']['endCursor']
                continue
            if not thread['isResolved']:
                if not thread['viewerCanResolve']:break
                refreshed=api(f'pulls/comments/{item["id"]}',repo)
                if any(refreshed.get(k)!=item.get(k) for k in ('user','body','in_reply_to_id','pull_request_url')):
                    break
                resolved=graphql('''mutation($thread:ID!){resolveReviewThread(input:{threadId:$thread}){
                    thread{id isResolved}}}''',thread=thread['id'])['resolveReviewThread']['thread']
                if not resolved['isResolved']:break
            with db:
                db.execute('INSERT OR IGNORE INTO resolved_reviews VALUES(?,?,?,?)',(item['id'],number,head,tasks.now()))
            break

def reconcile(db, repo=REPO):
    rows = db.execute("""SELECT r.*, p.candidate, p.vm, p.summary
                       FROM reviews r JOIN review_receipts p ON p.id=r.id
                       WHERE p.replied=0 AND r.repo=?""", (repo,)).fetchall()
    for row in rows:
        number = row['pr']
        pr = api(f'pulls/{number}', repo)
        if pr['head']['repo'] is None or pr['head']['repo']['full_name'] != repo or pr['base']['ref'] != 'main':
            continue
        head = pr['head']['sha']
        candidate = row['candidate']
        if head != candidate and api(f'compare/{candidate}...{head}', repo)['status'] not in ('ahead','identical'):
            continue
        url = pr['html_url']
        with db:
            db.execute("UPDATE reviews SET state='handled',updated=? WHERE id=?", (tasks.now(), row['id']))
            for task in db.execute("SELECT id,result FROM tasks WHERE state='review' AND repo=?", (repo,)).fetchall():
                result = json.loads(task['result'])
                if result.get('pr') != url or result.get('head') not in (row['head'],candidate):
                    continue
                result.update(head=candidate, vm=row['vm'], review=row['url'], revision_summary=row['summary'])
                db.execute("UPDATE tasks SET result=?,updated=? WHERE id=? AND state='review'",
                           (json.dumps(result,ensure_ascii=False),tasks.now(),task['id']))
                if task['result'] != json.dumps(result,ensure_ascii=False):
                    db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',
                               (task['id'],tasks.now(),'review','Reviewed revision '+candidate))
                tasks.write_handoff(db,task['id'])
        try:
            publish_receipt(row)
        except (CheckoutFailure, subprocess.SubprocessError, KeyError, TypeError):
            print(f'PR #{number} 的修订回执暂待补发。')
            continue
        with db:
            db.execute('UPDATE review_receipts SET replied=1 WHERE id=?',(row['id'],))

def settle_submitted(db):
    """A submitted task is complete only after its PR has actually merged, in any enabled repository.

    Dependents wait for `done`, so a merged PR left in `review` stalls the queue behind it.
    A PR closed without merging moves its task to `blocked`, so the stall is visible.
    """
    settled=[]
    for task in db.execute("SELECT * FROM tasks WHERE state='review'").fetchall():
        result=json.loads(task['result'] or '{}')
        match=PR_URL.fullmatch(result.get('pr') or '')
        if not match or match[1]!=task['repo'] or match[1] not in tasks.REPOSITORIES:
            continue
        try:
            pr=api('pulls/'+match[2],match[1])
        except (CheckoutFailure, subprocess.SubprocessError, ValueError):
            print(f'{task["id"]} 的 PR 状态暂时读不到，下一轮再核对。')
            continue
        if pr.get('merged_at'):
            state,error,detail='done','','PR merged: '+str(pr.get('merge_commit_sha'))
        elif pr.get('state')=='closed':
            result['next']='PR 已关闭且未合入。误关时重开 PR 再在台账 retry；不再需要时 cancel。'
            state,error,detail='blocked','PR closed without merging','PR closed without merging: '+result['pr']
        else:
            continue
        with db:
            changed=db.execute("UPDATE tasks SET state=?,error=?,result=?,updated=? WHERE id=? AND state='review'",
                               (state,error,json.dumps(result,ensure_ascii=False),tasks.now(),task['id'])).rowcount
            if not changed:continue
            db.execute('INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)',
                       (task['id'],tasks.now(),state,detail))
        tasks.write_handoff(db,task['id'])
        settled.append((task['id'],state))
    return settled

def target_repo(argv=None):
    """The repository this poller run serves. One scheduled rule per repository passes --repo."""
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo',default=REPO,help='owner/name; must be an enabled hub repository')
    repo=parser.parse_args(argv).repo
    if repo not in tasks.REPOSITORIES:
        parser.error(f'{repo} is not an enabled hub repository')
    return repo

def main(argv=None):
    repo=target_repo(argv)
    db=tasks.connect()
    try:
        poll(db,repo)
    finally:
        db.close()

def poll(db, repo):
    try:
        reconcile(db,repo)
    except (CheckoutFailure, subprocess.SubprocessError, KeyError, TypeError):
        # A reply failure should not stop intake. The next poll retries the persisted receipt.
        print('审查回执暂待补发。')
    # Merged-PR settlement already spans every enabled repository; one poller runs it.
    if repo==tasks.DEFAULT_REPO:
        settle_submitted(db)
    prs=list(pages('pulls?state=open&base=main',repo))
    events=[]
    for pr in prs:
        if (pr['head']['repo'] or {}).get('full_name')!=repo or (pr['user'] or {}).get('login')!=OWNER:continue
        labels={x['name'] for x in pr['labels']}
        number=pr['number'];head=pr['head']['sha']
        ready={'deliver','autofix'}.issubset(labels)
        can_resolve=db.execute('''SELECT 1 FROM reviews r JOIN review_receipts p ON p.id=r.id
                                  WHERE r.repo=? AND r.pr=? AND r.id LIKE 'inline-%' AND p.replied=1 AND p.candidate=?''',
                               (repo,number,head)).fetchone()
        if not ready and not can_resolve:continue
        inline=list(pages(f'pulls/{number}/comments',repo))
        if can_resolve:
            try:
                resolve_threads(db,pr,inline,repo)
            except (CheckoutFailure, subprocess.SubprocessError, KeyError, TypeError):
                print(f'PR #{number} 的讨论暂未关闭，下一轮再核对。')
        if not ready:continue
        sources=[('issue',f'issues/{number}/comments'),('review',f'pulls/{number}/reviews'),('inline',f'pulls/{number}/comments')]
        for source,path in sources:
            for item in inline if source=='inline' else pages(path,repo):
                text=instruction(item,head)
                if text is None:continue
                key=f'{source}-{item["id"]}'
                old=db.execute('SELECT * FROM reviews WHERE id=?',(key,)).fetchone()
                if old:
                    if old['repo']!=repo or old['pr']!=number:continue
                    if old['head']!=head or old['body']!=text:continue
                    if old['state']!='pending':continue
                else:
                    with db:db.execute('INSERT INTO reviews(id,pr,head,body,url,state,updated,repo) VALUES(?,?,?,?,?,?,?,?)',
                                       (key,number,head,text,item['html_url'],'pending',tasks.now(),repo))
                # Verify current PR head immediately before returning the event.
                current=api(f'pulls/{number}',repo)
                if (current['head']['sha']!=head or current['state']!='open' or current['base']['ref']!='main'
                    or not {'deliver','autofix'}.issubset({x['name'] for x in current['labels']})):continue
                # Kernel event id is stable. Repeated polling is safe even after a crash.
                events.append({'id':'owner-review-'+key,'type':'delivery.repair','subject':f'{repo}#{number}',
                               'summary':f'本人要求处理 PR #{number} 的审查意见',
                               'detail':json.dumps({'repo':repo,'number':number,'head':head,'kind':'owner-review',
                                                    'findings':[{'title':'本人审查意见','text':text}],
                                                    'ownerComment':{'id':key,'url':item['html_url']}},ensure_ascii=False),
                               'link':item['html_url']})
    print(f'{repo}：核对了 {len(prs)} 个 PR，{len(events)} 条本人修订指令。')
    if events:print('```agent-autoloop\n'+json.dumps({'events':events},ensure_ascii=False)+'\n```')

if __name__=='__main__':main()
