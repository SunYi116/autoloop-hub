import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import tasks
import reviews
import worker

class TaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.patch=patch.object(tasks,'ROOT',Path(self.tmp.name));self.patch.start()
        self.telemetry_patch=patch.object(worker.telemetry,'ROOT',Path(self.tmp.name));self.telemetry_patch.start()
        self.db=tasks.connect()
    def tearDown(self):
        self.db.close();self.patch.stop();self.telemetry_patch.stop();self.tmp.cleanup()
    def add(self,identity,priority=2,deps=None):
        return tasks.add(self.db,dict(id=identity,title='Task',goal='Goal',acceptance='Evidence',priority=priority,dependencies=deps or []))
    def test_priority_dependencies_and_single_claim(self):
        self.add('first',2);self.add('dependent',0,['first']);self.add('urgent',1)
        self.assertEqual(tasks.claim(self.db)['id'],'urgent')
        other=tasks.connect();self.assertIsNone(tasks.claim(other));other.close()
        tasks.finish(self.db,'urgent','review',{})
        self.assertEqual(tasks.claim(self.db)['id'],'first')
        tasks.finish(self.db,'first','done',{})
        self.assertEqual(tasks.claim(self.db)['id'],'dependent')
    def test_replayed_task_cannot_change_scope(self):
        self.add('x');self.add('x')
        with self.assertRaises(ValueError):tasks.add(self.db,dict(id='x',title='Changed',goal='Goal',acceptance='Evidence'))
    def test_blocked_dependencies_do_not_run(self):
        self.add('x');self.add('y',0,['x']);tasks.claim(self.db)
        tasks.finish(self.db,'x','blocked',{},'Model offline')
        self.assertIsNone(tasks.claim(self.db))
        self.assertTrue((tasks.ROOT/'handoffs/x.json').exists())
    def test_double_finish_is_rejected(self):
        self.add('x');tasks.claim(self.db);tasks.finish(self.db,'x','done',{})
        with self.assertRaises(RuntimeError):tasks.finish(self.db,'x','done',{})
    def test_decision_scope_expiry_and_revoke(self):
        with self.db:
            for row in [('a','repo','q','user',None,tasks.now(),1),('b','repo','q','user','2000-01-01',tasks.now(),1),('c','other','q','user',None,tasks.now(),1),('d','repo','q','user',None,tasks.now(),0)]:self.db.execute('INSERT INTO decisions VALUES(?,?,?,?,?,?,?)',row)
        self.assertEqual([r['id'] for r in tasks.decisions(self.db,'repo')],['a'])
    def test_feishu_policy_is_opt_in_and_replay_cannot_restore_revoked_decision(self):
        proposal={'title':'Analyze','goal':'Compare the observed results','acceptance':'Identify the main cause'}
        for identity in ('x','y'):
            self.add(identity)
            self.assertEqual(tasks.claim(self.db)['id'],identity)
            tasks.finish(self.db,identity,'review',{'proposal':proposal})
        with self.assertRaises(ValueError):tasks.enqueue_followup(self.db,'x',use_policy=True)
        child=tasks.enqueue_followup(self.db,'x',card=42)
        self.assertTrue(tasks.followup_policy(self.db))
        self.assertIsNone(tasks.claim(self.db))
        child2=tasks.enqueue_followup(self.db,'y',use_policy=True)
        self.assertNotEqual(child,child2)
        self.assertEqual(tasks.enqueue_followup(self.db,'x',card=42),child)
        with self.db:self.db.execute('UPDATE decisions SET active=0')
        self.assertEqual(tasks.enqueue_followup(self.db,'x',card=42),child)
        self.assertFalse(tasks.followup_policy(self.db))
        with self.db:self.db.execute("UPDATE tasks SET state='done' WHERE id='x'")
        row=tasks.claim(self.db)
        self.assertEqual((row['id'],row['kind'],json.loads(row['dependencies'])),(child,'plan',['x']))

    def test_model_retries_only_clean_transient_failure(self):
        def simulate(code):
            def call(args,**kw):
                if args[-2].endswith('-1.report'):
                    kw['stderr'].write(code)
                    return worker.sp.CompletedProcess(args,1)
                Path(args[-2]).write_text('Second attempt worked', encoding='utf-8')
                return worker.sp.CompletedProcess(args,0)
            return call
        with patch.object(worker.sp,'run',side_effect=simulate('503 Service Unavailable')) as run, patch.object(worker.time,'sleep'), patch.object(worker,'command',side_effect=['base','']):
            report,note=worker.run_model({'attempts':0},tasks.ROOT,tasks.ROOT,'base','prompt')
            self.assertEqual((report,run.call_count),('Second attempt worked',2))
            self.assertIn('重试一次',note)
        with patch.object(worker.sp,'run',side_effect=simulate('503 Service Unavailable')) as run, patch.object(worker,'command',side_effect=['base',' M docs/example.md']):
            with self.assertRaises(RuntimeError):worker.run_model({'attempts':1},tasks.ROOT,tasks.ROOT,'base','prompt')
            self.assertEqual(run.call_count,1)
        with patch.object(worker.sp,'run',side_effect=simulate('401 Unauthorized')) as run:
            with self.assertRaisesRegex(RuntimeError,'恢复登录'):worker.run_model({'attempts':2},tasks.ROOT,tasks.ROOT,None,'prompt')
            self.assertEqual(run.call_count,1)

    def test_optional_proposal_stays_in_ledger(self):
        proposal={'title':'Analyze','goal':'Compare evidence','acceptance':'Write a conclusion'}
        with patch.object(worker,'execute',return_value=('review',{'proposal':proposal})),contextlib.redirect_stdout(io.StringIO()) as output:
            self.add('parent')
            worker.main()
        self.assertNotIn('agent-autoloop',output.getvalue())
        row=self.db.execute('SELECT result FROM tasks WHERE id=?',('parent',)).fetchone()
        self.assertEqual(json.loads(row['result'])['proposal'],proposal)
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks').fetchone()[0],1)
        self.assertFalse(tasks.followup_policy(self.db))

    def test_checkout_failure_goes_to_model_and_recovers_without_card(self):
        self.add('parent')
        diagnosis={'decision':'retry','summary':'下载暂时中断。','source':'test'}
        with patch.object(worker,'execute',side_effect=[worker.CheckoutFailure('checkout'),('review',{})]) as run, patch.object(worker.receipt_triage,'diagnose',return_value=diagnosis) as triage, contextlib.redirect_stdout(io.StringIO()) as output:
            worker.run_queue(self.db)
        triage.assert_called_once_with('checkout',can_retry=True,task_id='parent')
        self.assertEqual(run.call_count,2)
        self.assertNotIn('agent-autoloop',output.getvalue())
        row=self.db.execute('SELECT state,result FROM tasks').fetchone()
        self.assertEqual(row['state'],'review')
        self.assertIn('自动重试',json.loads(row['result'])['recovery'])

    def test_login_failure_needs_owner_and_raw_error_is_private(self):
        self.add('parent')
        diagnosis={'decision':'hold','summary':'工位机需要恢复登录。','source':'test'}
        error=RuntimeError('登录或授权失效 secret-command')
        with patch.object(worker,'execute',side_effect=error) as run, patch.object(worker.receipt_triage,'diagnose',return_value=diagnosis) as triage, contextlib.redirect_stdout(io.StringIO()) as output:
            worker.run_queue(self.db)
        triage.assert_called_once_with('codex_login',can_retry=False,task_id='parent')
        self.assertEqual(run.call_count,1)
        card=json.loads(output.getvalue().splitlines()[2])['ask'][0]
        self.assertIn('登录已恢复',card['options'][0])
        self.assertNotIn('secret-command',output.getvalue())
        self.assertIn('secret-command',(tasks.ROOT/'work/parent/failure-1.log').read_text(encoding='utf-8'))

    def test_development_retry_preserves_the_checked_candidate(self):
        root=tasks.ROOT/'work/x'
        (root/'repo').mkdir(parents=True)
        sha='a'*40
        (root/'candidate.json').write_text(json.dumps({'sha':sha,'summary':'Existing candidate','extra':{}}), encoding='utf-8')
        task={'id':'x','kind':'develop','attempts':1,'repo':tasks.DEFAULT_REPO}
        vm={'id':'vm-fixture','exit_code':0,'disk_and_keys_removed':True}
        pr={'head':{'sha':sha,'repo':{'full_name':tasks.DEFAULT_REPO}},'base':{'ref':'main'},'state':'open','html_url':'https://example.test/pr/17'}
        origin='https://github.com/'+tasks.DEFAULT_REPO+'.git'
        git=[origin,'autoloop/task-x',sha,'','',origin,origin,sha+' refs/heads/autoloop/task-x']
        with patch.object(worker,'command',side_effect=git),patch.object(worker,'prepare') as prepare, patch.object(worker.sp,'run',return_value=worker.sp.CompletedProcess([],0,json.dumps(vm),'')),patch.object(worker,'api',return_value=[pr]):
            state,result=worker.execute(self.db,task)
            prepare.assert_not_called()
            self.assertEqual((state,result['head'],result['vm']),('review',sha,'vm-fixture'))
        with patch.object(worker,'command',side_effect=[origin,'autoloop/task-x','b'*40,'']),patch.object(worker.sp,'run') as run:
            with self.assertRaisesRegex(RuntimeError,'偏离'):worker.execute(self.db,task)
            run.assert_not_called()

    def test_inline_receipt_replies_to_root_and_deduplicates(self):
        owner={'login':'<your-github>'}
        row={'pr':17,'repo':tasks.DEFAULT_REPO,'id':'inline-21','candidate':'a'*40,'vm':'vm-fixture','summary':'Fixed','url':'https://example.test'}
        root={'id':20,'user':owner,'body':'original'}
        request={'id':21,'in_reply_to_id':20,'user':owner,'body':'command'}
        with patch.object(reviews,'pages',return_value=[root,request]),patch.object(reviews,'command') as send:
            reviews.publish_receipt(row)
            args=send.call_args.args[0]
            self.assertIn('repos/<your-github>/<your-repo>/pulls/17/comments/20/replies',args)
            self.assertIn('<!-- autoloop-review:inline-21 -->',args[-1])
        reply={'id':22,'in_reply_to_id':20,'user':owner,'body':'<!-- autoloop-review:inline-21 -->'}
        with patch.object(reviews,'pages',return_value=[root,request,reply]),patch.object(reviews,'command') as send:
            reviews.publish_receipt(row)
            send.assert_not_called()

    def test_thread_resolves_only_after_owner_confirms_the_repaired_head(self):
        head='a'*40
        owner={'login':'<your-github>'}
        root={'id':20,'node_id':'comment-node','user':owner,'body':'request'}
        receipt={'id':22,'in_reply_to_id':20,'user':owner,'body':'<!-- autoloop-review:inline-20 -->'}
        reply={'id':23,'in_reply_to_id':20,'user':owner,'body':'/autoloop resolve '+head}
        with self.db:
            self.db.execute('INSERT INTO reviews(id,pr,head,body,url,state,updated,repo) VALUES(?,?,?,?,?,?,?,?)',('inline-20',17,'b'*40,'request','url','handled',tasks.now(),tasks.DEFAULT_REPO))
            self.db.execute('INSERT INTO review_receipts VALUES(?,?,?,?,?)',('inline-20',head,'vm-fixture','summary',1))
        pr={'number':17,'node_id':'pr-node','head':{'sha':head}}
        live={'node':{'headRefOid':head,'state':'OPEN','baseRefName':'main','isCrossRepository':False,
                      'reviewThreads':{'nodes':[{'id':'thread-node','isResolved':False,'viewerCanResolve':True,
                                                 'comments':{'nodes':[{'id':'comment-node'}]}}],
                                       'pageInfo':{'hasNextPage':False}}}}
        with patch.object(reviews,'graphql',side_effect=[live,{'resolveReviewThread':{'thread':{'isResolved':True}}}]) as gql, patch.object(reviews,'api',return_value=reply):
            reviews.resolve_threads(self.db,pr,[root,receipt,{**reply,'user':{'login':'outsider'}}])
            gql.assert_not_called()
            reviews.resolve_threads(self.db,pr,[root,receipt,reply])
            reviews.resolve_threads(self.db,pr,[root,receipt,reply])
            self.assertEqual(gql.call_count,2)
    def test_owner_comment_must_bind_current_head(self):
        head='a'*40
        item={'user':{'login':'<your-github>'},'body':'/autoloop revise '+head+'\nFix this issue'}
        self.assertEqual(reviews.instruction(item,head),'Fix this issue')
        self.assertIsNone(reviews.instruction(item,'b'*40))
        self.assertIsNone(reviews.instruction({**item,'user':{'login':'outsider'}},head))
        self.assertIsNone(reviews.instruction({**item,'commit_id':'b'*40},head))
        self.assertIsNone(reviews.instruction({**item,'body':'Please fix'},head))

    def test_review_receipt_waits_for_push_and_reuses_existing_reply(self):
        old,candidate='a'*40,'b'*40
        url='https://github.com/<your-github>/<your-repo>/pull/17'
        self.add('x')
        tasks.claim(self.db)
        tasks.finish(self.db,'x','review',{'pr':url,'head':old})
        with self.db:
            self.db.execute('INSERT INTO reviews(id,pr,head,body,url,state,updated,repo) VALUES(?,?,?,?,?,?,?,?)',('issue-17',17,old,'request',url+'#issuecomment-17','pending',tasks.now(),tasks.DEFAULT_REPO))
            self.db.execute('INSERT INTO review_receipts(id,candidate,vm,summary) VALUES(?,?,?,?)',('issue-17',candidate,'vm-fixture','修正字段说明'))
        pr={'html_url':url,'head':{'sha':old,'repo':{'full_name':'<your-github>/<your-repo>'}},'base':{'ref':'main'}}
        def github(path,repo):
            self.assertEqual(repo,tasks.DEFAULT_REPO)
            if path=='pulls/17':return pr
            if path.startswith('compare/'):return {'status':'behind'}
            raise AssertionError(path)
        with patch.object(reviews,'api',side_effect=github),patch.object(reviews,'command') as reply:
            reviews.reconcile(self.db)
            reply.assert_not_called()
            self.assertEqual(self.db.execute('SELECT state FROM reviews').fetchone()[0],'pending')
        pr['head']['sha']=candidate
        existing=[{'body':'<!-- autoloop-review:issue-17 -->','user':{'login':'<your-github>'}}]
        with patch.object(reviews,'api',side_effect=github),patch.object(reviews,'pages',return_value=existing),patch.object(reviews,'command') as reply:
            reviews.reconcile(self.db)
            reply.assert_not_called()
        self.assertEqual(self.db.execute('SELECT replied FROM review_receipts').fetchone()[0],1)
        handoff=json.loads((tasks.ROOT/'handoffs/x.json').read_text(encoding='utf-8'))
        self.assertEqual(handoff['result']['head'],candidate)
        self.assertEqual(handoff['result']['vm'],'vm-fixture')


    def test_repo_policy_scope_allowlist_and_blocklist(self):
        import autofix
        import fnmatch
        allowed_cases = [
            'src/app.py',
            'tests/test_app.py',
            'docs/guide.md',
            'README.md',
        ]
        denied_cases = [
            '.env',
            '.env.local',
            'secrets.pem',
            'model.pt',
            'weights.safetensors',
        ]
        for path in allowed_cases:
            self.assertTrue(worker.path_allowed(tasks.DEFAULT_REPO, path), path)
            af_ok = (any(fnmatch.fnmatch(path, g) for g in autofix.ALLOWED)
                     and not any(fnmatch.fnmatch(path, g) for g in autofix.DENIED))
            self.assertTrue(af_ok, 'autofix should allow ' + path)
        for path in denied_cases:
            self.assertFalse(worker.path_allowed(tasks.DEFAULT_REPO, path), path)
            af_ok = (any(fnmatch.fnmatch(path, g) for g in autofix.ALLOWED)
                     and not any(fnmatch.fnmatch(path, g) for g in autofix.DENIED))
            self.assertFalse(af_ok, 'autofix should deny ' + path)

    def test_cross_platform_guards_and_strict_arbiter(self):
        from unittest import mock
        import hub_config
        import gemini_arbiter
        self.assertFalse(hub_config.path_allowed(tasks.DEFAULT_REPO, 'configs/.env'))
        self.assertFalse(hub_config.path_allowed(tasks.DEFAULT_REPO, 'sub/dir/.env.prod'))
        self.assertIsInstance(hub_config.subprocess_kwargs(), dict)
        fake_bad = mock.Mock(returncode=0, stdout='VERDICT: MUST_FIX (not OVERRIDE_OK)\nreason', stderr='')
        with mock.patch('subprocess.run', return_value=fake_bad):
            self.assertEqual(gemini_arbiter.arbitrate('test')['verdict'], 'UNAVAILABLE')
        fake_ok = mock.Mock(returncode=0, stdout='VERDICT: OVERRIDE_OK\nstyle only', stderr='')
        with mock.patch('subprocess.run', return_value=fake_ok):
            self.assertEqual(gemini_arbiter.arbitrate('test')['verdict'], 'OVERRIDE_OK')

    def test_remember_ssh_utf8_transport_and_optional_syncbox(self):
        import base64
        import importlib.util
        import json
        from pathlib import Path
        repo_root = Path(__file__).resolve().parent.parent

        # 1. Verify memory/remember uses base64 JSON + LC_ALL=C.UTF-8 over SSH
        rem_text = (repo_root / 'memory' / 'remember').read_text(encoding='utf-8')
        self.assertIn('LC_ALL=C.UTF-8', rem_text)
        self.assertIn('b64encode', rem_text)
        self.assertIn('b64decode', rem_text)
        self.assertNotIn("printf '%q ' \"$@\"", rem_text)

        sample_argv = ['project', '中文记忆测试：SyncBox/ 与 "引号" $var 正常透传']
        encoded = base64.b64encode(json.dumps(sample_argv, ensure_ascii=False).encode('utf-8')).decode('ascii')
        decoded = json.loads(base64.b64decode(encoded).decode('utf-8'))
        self.assertEqual(decoded, sample_argv)

        # 2. Verify optional/syncbox/init_syncbox.py creates expected layout idempotently
        import tempfile
        spec = importlib.util.spec_from_file_location('init_syncbox', repo_root / 'optional' / 'syncbox' / 'init_syncbox.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            sb_gen = Path(td) / 'SyncBoxGeneral'
            created1 = mod.init_syncbox(sb_gen, preset='general')
            self.assertTrue((sb_gen / '.stignore').is_file())
            self.assertTrue((sb_gen / 'inbox' / 'scratch.md').is_file())
            self.assertTrue((sb_gen / 'docs').is_dir())
            self.assertGreater(len(created1), 0)
            # Second call without force must be a no-op
            self.assertEqual(mod.init_syncbox(sb_gen, preset='general'), [])
            sb_res = Path(td) / 'SyncBoxResearch'
            mod.init_syncbox(sb_res, preset='research')
            self.assertTrue((sb_res / 'papers' / 'refs').is_dir())
            self.assertTrue((sb_res / 'papers' / 'figures').is_dir())
            gi_path = mod.install_global_gitignore(Path(td) / '.gitignore_global', configure_git=False)
            self.assertIn('*.safetensors', gi_path.read_text(encoding='utf-8'))

        # 3. Verify dynamic multi-project shared_memory discovery & validation
        import shared_memory
        with tempfile.TemporaryDirectory() as td:
            src_dir = Path(td) / 'source'
            src_dir.mkdir()
            (src_dir / 'profile.md').write_text('# Profile\n- concise\n', encoding='utf-8')
            (src_dir / 'resources.md').write_text('# Resources\n- local\n', encoding='utf-8')
            (src_dir / 'my-new-proj.md').write_text('# New Project\n- active\n', encoding='utf-8')
            (src_dir / 'workflow.md').write_text('# Workflow\n- rule\n', encoding='utf-8')
            orig_cache = shared_memory.CACHE
            try:
                shared_memory.CACHE = Path(td) / 'current.json'
                bundle = shared_memory.compile_source(src_dir)
                shared_memory.validate_bundle(bundle)
                self.assertEqual(
                    tuple(bundle['documents'].keys()),
                    ('profile', 'resources', 'my-new-proj', 'workflow'),
                )
                self.assertEqual(
                    shared_memory._resolve_project_doc('owner/my-new-proj', bundle['documents']),
                    'my-new-proj',
                )
            finally:
                shared_memory.CACHE = orig_cache

    def test_setup_check_survives_cp1252_stdout(self):
        import os, subprocess, sys
        repo_root = Path(__file__).resolve().parent.parent
        env = dict(os.environ, PYTHONIOENCODING='cp1252')
        res = subprocess.run(
            [sys.executable, str(repo_root / 'scripts' / 'setup.py'), '--check'],
            capture_output=True,
            env=env,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr.decode('utf-8', errors='replace'))

    def test_agy_ask_and_codex_worker_local_and_ssh_dry_run(self):
        import importlib.util, os, subprocess, sys, tempfile
        from unittest import mock
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / 'home'
            fake_home.mkdir()
            env = dict(os.environ, PYTHONIOENCODING='utf-8', HOME=str(fake_home), USERPROFILE=str(fake_home))
            env.pop('AUTOLOOP_REMOTE_SSH', None)
            brief = Path(td) / 'brief.md'
            brief.write_text('Small project co-dev brief: 中文与英文混合测试\n', encoding='utf-8')

            # 1. Cross-host SSH dry-run for agy-ask
            r1 = subprocess.run(
                [sys.executable, str(repo_root / 'collab' / 'agy-ask'), '--ssh', 'demo-hub', '--plan', '--file', str(brief), '--dry-run'],
                capture_output=True, text=True, encoding='utf-8', env=env,
            )
            self.assertEqual(r1.returncode, 0, msg=r1.stderr)
            d1 = json.loads(r1.stdout)
            self.assertEqual(d1['transport'], 'ssh')
            self.assertEqual(d1['ssh_host'], 'demo-hub')
            self.assertEqual(d1['request']['target'], 'gemini')
            self.assertIn('中文与英文混合测试', d1['request']['prompt'])

            # 2. agy-ask must reject --ssh + --provider without --model (prevent silent wrong-model fallback)
            r_bad_prov = subprocess.run(
                [sys.executable, str(repo_root / 'collab' / 'agy-ask'), '--ssh', 'demo-hub', '--provider', 'agy_opus', '--dry-run', 'Plan'],
                capture_output=True, text=True, encoding='utf-8', env=env,
            )
            self.assertNotEqual(r_bad_prov.returncode, 0)
            self.assertIn('--model', r_bad_prov.stderr)

            # 3. Cross-host SSH dry-run for codex-worker + caller-relative --output in SSH mode
            r2 = subprocess.run(
                [sys.executable, str(repo_root / 'collab' / 'codex-worker'), '--ssh', 'demo-hub', '--mode', 'dev', '--cwd', '~/SyncBox/prototypes/demo', '--output', 'out.md', '--dry-run', 'Implement helper'],
                capture_output=True, text=True, encoding='utf-8', env=env,
            )
            self.assertEqual(r2.returncode, 0, msg=r2.stderr)
            d2 = json.loads(r2.stdout)
            self.assertEqual(d2['transport'], 'ssh')
            self.assertEqual(d2['request']['mode'], 'dev')
            self.assertEqual(d2['request']['cwd'], '~/SyncBox/prototypes/demo')
            self.assertEqual(d2['output_path'], 'out.md')

            # 4. Single-machine local dry-run with isolated HOME, --local overriding AUTOLOOP_REMOTE_SSH,
            #    and --output resolved relative to --cwd in local mode
            fake_bin = Path(td) / 'fake-codex'
            fake_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            subdir = Path(td) / 'my-tool'
            subdir.mkdir()
            env_local = dict(env, CODEX_BIN=str(fake_bin), AUTOLOOP_REMOTE_SSH='should-be-ignored')
            r3 = subprocess.run(
                [sys.executable, str(repo_root / 'collab' / 'codex-worker'), '--local', '--mode', 'review', '--cwd', str(subdir), '--output', 'review.md', '--dry-run', 'Check code'],
                capture_output=True, text=True, encoding='utf-8', env=env_local,
            )
            self.assertEqual(r3.returncode, 0, msg=r3.stderr)
            d3 = json.loads(r3.stdout)
            self.assertTrue(d3['dry_run'])
            self.assertNotIn('transport', d3)
            self.assertEqual(d3['cmd'][0], str(fake_bin))
            self.assertEqual(Path(d3['output_path']), subdir / 'review.md')

            # 5. collab-dispatch always passes --local so AUTOLOOP_REMOTE_SSH never hijacks local orchestration
            cd_text = (repo_root / 'collab' / 'collab-dispatch').read_text(encoding='utf-8')
            self.assertIn('[sys.executable, AGY_ASK, "--local"', cd_text)
            self.assertIn('[sys.executable, CODEX_WORKER, "--local"', cd_text)

            # 6. remote_ask.dispatch turns SSH TimeoutExpired into structured error instead of traceback
            spec = importlib.util.spec_from_file_location('remote_ask', repo_root / 'collab' / 'remote_ask.py')
            ra = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(ra)
            with mock.patch.object(ra.subprocess, 'run', side_effect=subprocess.TimeoutExpired('ssh', 60)):
                res_timeout = ra.dispatch({'target': 'codex', 'prompt': 'hi', 'timeout': 30}, ssh_host='demo-hub')
            self.assertFalse(res_timeout['ok'])
            self.assertIn('timeout', res_timeout['error'].lower())

            # 7. Docs quote remote tilde --cwd paths so local shells do not expand '~'
            doc_text = (repo_root / 'docs' / 'small-project-co-dev.md').read_text(encoding='utf-8')
            self.assertNotIn('--cwd ~/', doc_text)
            self.assertIn("--cwd '~/", doc_text)

    def test_full_repo_audit_hardening_guards(self):
        import importlib.util, os, subprocess, tempfile
        from unittest import mock
        import shared_memory
        repo_root = Path(__file__).resolve().parent.parent

        # 1. shared_memory: Feishu/Lark webhook blocked & requested_prompt avoids false positives
        feishu_sample = 'https://open.' + 'feishu.cn/open-apis/bot/v2/hook/' + 'sample01'
        lark_sample = 'https://open.' + 'larksuite.com/open-apis/bot/v2/hook/' + 'sample02'
        self.assertIsNotNone(shared_memory.SECRET.search(feishu_sample))
        self.assertIsNotNone(shared_memory.SECRET.search(lark_sample))
        with tempfile.TemporaryDirectory() as td:
            src_dir = Path(td) / 'source'
            src_dir.mkdir()
            (src_dir / 'profile.md').write_text('# Profile\n- ok\n', encoding='utf-8')
            (src_dir / 'resources.md').write_text('# Resources\n- secret-host\n', encoding='utf-8')
            (src_dir / 'project.md').write_text('# Generic\n- default-proj\n', encoding='utf-8')
            orig_cache = shared_memory.CACHE
            try:
                shared_memory.CACHE = Path(td) / 'current.json'
                bundle = shared_memory.compile_source(src_dir)
                shared_memory.CACHE.write_text(json.dumps(bundle, ensure_ascii=False), encoding='utf-8')
                self.assertEqual(shared_memory.requested_prompt('审查机器学习代码'), '')
                self.assertEqual(shared_memory.requested_prompt('review other/project'), '')
            finally:
                shared_memory.CACHE = orig_cache

        # 2. remember.py: blocks webhook & lowercases --doc names so publish never bricks
        spec_rem = importlib.util.spec_from_file_location('remember_mod', repo_root / 'memory' / 'remember.py')
        rem = importlib.util.module_from_spec(spec_rem)
        spec_rem.loader.exec_module(rem)
        with self.assertRaises(ValueError):
            rem.check_no_secrets('webhook ' + feishu_sample)
        with tempfile.TemporaryDirectory() as td:
            orig_src = rem.SOURCE
            try:
                rem.SOURCE = Path(td) / 'src'
                doc_p = rem.resolve_doc('MyProject', allow_create=True)
                self.assertEqual(doc_p.name, 'myproject.md')
            finally:
                rem.SOURCE = orig_src

        # 3. SyncBox .stignore blocks .git, .env, and model weights
        spec_sb = importlib.util.spec_from_file_location('init_syncbox', repo_root / 'optional' / 'syncbox' / 'init_syncbox.py')
        sb = importlib.util.module_from_spec(spec_sb)
        spec_sb.loader.exec_module(sb)
        for pat in ('.git', '.env', '.env.*', '*.safetensors', '*.pem', '*.key'):
            self.assertIn(pat, sb.STIGNORE_CONTENT)

        # 4. remote_ask.dispatch preserves JSON containing U+2028/U+2029
        spec_ra = importlib.util.spec_from_file_location('remote_ask', repo_root / 'collab' / 'remote_ask.py')
        ra = importlib.util.module_from_spec(spec_ra)
        spec_ra.loader.exec_module(ra)
        payload = json.dumps({'ok': True, 'response': 'line1\u2028line2\u2029line3'}, ensure_ascii=False)
        fake_cp = subprocess.CompletedProcess(['ssh'], 0, stdout=payload + '\n', stderr='')
        with mock.patch.object(ra.subprocess, 'run', return_value=fake_cp):
            out = ra.dispatch({'target': 'gemini', 'prompt': 'hi', 'timeout': 30}, ssh_host='demo-hub')
        self.assertTrue(out['ok'])
        self.assertIn('\u2028', out['response'])

        # 5. hub static regression guards (no ROBOCOOP_REPO, core.quotePath=false, path_allowed in autofix, AUTOLOOP_TASK_HOME in claude_bridge)
        w_text = (repo_root / 'hub' / 'worker.py').read_text(encoding='utf-8')
        self.assertNotIn('ROBOCOOP_REPO', w_text)
        self.assertIn('core.quotePath=false', w_text)
        a_text = (repo_root / 'hub' / 'autofix.py').read_text(encoding='utf-8')
        self.assertIn('hub_config.path_allowed(REPO', a_text)
        self.assertNotIn("os.path.expanduser('~/.local/bin/gh')", a_text)
        cb_text = (repo_root / 'hub' / 'claude_bridge.py').read_text(encoding='utf-8')
        self.assertIn('AUTOLOOP_TASK_HOME', cb_text)

    def test_plan_impact_replan_gate_pauses_downstream_and_builds_delta_brief(self):
        # 1. Parsing PLAN_IMPACT trailer
        self.assertEqual(tasks.parse_plan_impact('All good.\nPLAN_IMPACT: none | matches spec'), {'level': 'none', 'reason': 'matches spec'})
        self.assertEqual(tasks.parse_plan_impact('Done.\nPLAN_IMPACT: major | Step 5 jumped +13pp, reprioritize Step 6'), {'level': 'major', 'reason': 'Step 5 jumped +13pp, reprioritize Step 6'})
        self.assertEqual(tasks.parse_plan_impact('No trailer here'), {'level': 'none', 'reason': ''})

        # 2. Graph: root -> child1 -> grandchild; unrelated stays untouched
        tasks.add(self.db, {'id': 'up', 'title': 'Upstream', 'goal': 'Run training', 'acceptance': 'Metrics pass', 'kind': 'develop', 'priority': 1})
        tasks.add(self.db, {'id': 'down1', 'title': 'Downstream 1', 'goal': 'Follow up', 'acceptance': 'OK', 'kind': 'develop', 'priority': 2, 'dependencies': ['up']})
        tasks.add(self.db, {'id': 'down2', 'title': 'Downstream 2', 'goal': 'Transitive', 'acceptance': 'OK', 'kind': 'develop', 'priority': 3, 'dependencies': ['down1']})
        tasks.add(self.db, {'id': 'other', 'title': 'Unrelated', 'goal': 'Independent', 'acceptance': 'OK', 'kind': 'develop', 'priority': 2})

        # none / minor must NOT pause downstream tasks
        self.assertEqual(tasks.apply_plan_impact(self.db, 'up', {'level': 'none', 'reason': ''}), [])
        self.assertEqual(tasks.apply_plan_impact(self.db, 'up', {'level': 'minor', 'reason': 'small tweak'}), [])
        self.assertEqual(self.db.execute('SELECT state FROM tasks WHERE id=?', ('down1',)).fetchone()['state'], 'ready')

        # major MUST pause direct + transitive ready downstream tasks, leaving unrelated ready
        impact = {'level': 'major', 'reason': 'API contract changed'}
        paused = tasks.apply_plan_impact(self.db, 'up', impact)
        self.assertEqual(paused, ['down1', 'down2'])
        self.assertEqual(self.db.execute('SELECT state FROM tasks WHERE id=?', ('down1',)).fetchone()['state'], 'blocked')
        self.assertEqual(self.db.execute('SELECT state FROM tasks WHERE id=?', ('down2',)).fetchone()['state'], 'blocked')
        self.assertEqual(self.db.execute('SELECT state FROM tasks WHERE id=?', ('other',)).fetchone()['state'], 'ready')

        # 3. Delta Brief includes upstream context, plan_impact, and dependent downstream tasks
        with self.db:
            self.db.execute('UPDATE tasks SET state=?, result=? WHERE id=?',
                            ('review', json.dumps({'head': 'a'*40, 'plan_impact': impact, 'completed': 'PR ready'}), 'up'))
        brief = tasks.build_replan_brief(self.db, 'up')
        self.assertIn('# Delta Re-plan Brief: `up`', brief)
        self.assertIn('API contract changed', brief)
        self.assertIn('`down1` (blocked)', brief)

    def test_feishu_decision_cards_structured_and_recommended(self):
        repo_root = Path(__file__).resolve().parent.parent
        gb = (repo_root / 'hub' / 'gemini_bridge.py').read_text(encoding='utf-8')
        pw = (repo_root / 'hub' / 'plan_worker.py').read_text(encoding='utf-8')
        af = (repo_root / 'hub' / 'autofix.py').read_text(encoding='utf-8')
        wk = (repo_root / 'hub' / 'worker.py').read_text(encoding='utf-8')

        self.assertIn("'failure': 'timeout'", gb)
        self.assertIn('（推荐）', gb)
        self.assertIn("'timeout':", pw)
        self.assertIn('【推荐方案】', pw)
        self.assertIn('（推荐）', pw)
        self.assertIn('【推荐方案】', af)
        self.assertIn('（推荐）', af)
        self.assertIn('disallowed paths', wk)
        self.assertIn('【具体线索】', wk)
        self.assertIn('（推荐）', wk)

    def test_handoff_sync_workflow_contract(self):
        repo_root = Path(__file__).resolve().parent.parent
        wf = (repo_root / '.github' / 'workflows' / 'handoff-sync.yml').read_text(encoding='utf-8')
        doc = (repo_root / 'docs' / 'agent-handoff-protocol.md').read_text(encoding='utf-8')
        self.assertIn('types: [opened, closed]', wf)
        self.assertIn('issues: write', wf)
        self.assertIn("labels: 'agent-handoff'", wf)
        self.assertIn('!item.pull_request', wf)
        self.assertIn('pulls.listFiles', wf)
        self.assertIn('pr.merged', wf)
        self.assertIn('agent-handoff', doc)

    def test_optional_autoloop_monitor_sanitized_and_complete(self):
        repo_root = Path(__file__).resolve().parent.parent
        mon = repo_root / 'apps' / 'mcp-app'
        for rel in ('plugin.json', 'mcp_config.json', 'package.json', 'build.mjs', 'README.md', 'src/server.mjs', 'src/app.js'):
            p = mon / rel
            self.assertTrue(p.is_file(), f'missing {rel}')
            text = p.read_text(encoding='utf-8')
            for forbidden in ('SunYi116', 'vla-adapter', 'fleet-vla'):
                self.assertNotIn(forbidden, text, f'personal literal {forbidden} leaked in {rel}')
            self.assertNotRegex(text, r'\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+\b', f'CGNAT IP leaked in {rel}')

    def test_no_personal_project_literals_in_public_code(self):
        repo_root = Path(__file__).resolve().parent.parent
        personal_tokens = ('vla-adapter', 'vla_adapter', 'fleet-vla', 'robocoop', 'scale_up_v2')
        for folder in ('hub', 'dashboard', 'apps', 'collab', 'memory', 'scripts'):
            base = repo_root / folder
            if not base.exists():
                continue
            for p in base.rglob('*'):
                if not p.is_file() or p.name == 'test_tasks.py' or 'node_modules' in p.parts:
                    continue
                if p.suffix not in ('.py', '.js', '.mjs', '.ts', '.json', '.md', '.sh', '.html'):
                    continue
                text = p.read_text(encoding='utf-8', errors='ignore')
                for tok in personal_tokens:
                    self.assertNotIn(tok, text, f'personal project token {tok!r} found in {p.relative_to(repo_root)}')

    def test_not_before_gates_claim_until_the_time_passes(self):
        tasks.add(self.db,dict(id='freeze-eval',title='Final eval',goal='Run once after freeze',acceptance='Archive',
                               priority=0,not_before='2999-01-03T00:00:00+08:00'))
        self.add('later',3)
        # A gated task is skipped, even at higher priority; ungated work still runs.
        self.assertEqual(tasks.claim(self.db)['id'],'later')
        tasks.finish(self.db,'later','done',{})
        self.assertIsNone(tasks.claim(self.db))
        self.assertEqual(self.db.execute("SELECT not_before FROM tasks WHERE id='freeze-eval'").fetchone()[0],
                         '2999-01-02T16:00:00+00:00')
        tasks.set_not_before(self.db,'freeze-eval','2000-01-01T00:00:00Z')
        self.assertEqual(tasks.claim(self.db)['id'],'freeze-eval')
        with self.assertRaises(ValueError):tasks.set_not_before(self.db,'freeze-eval',None)  # running: not changed

    def test_not_before_rejects_naive_or_malformed_times(self):
        for bad in ('2027-01-03T00:00:00','next week',20270103):
            with self.assertRaises(ValueError):
                tasks.add(self.db,dict(id='x',title='T',goal='G',acceptance='A',not_before=bad))
        self.add('y');self.add('y')  # replay without a gate is still idempotent
        with self.assertRaises(ValueError):
            tasks.add(self.db,dict(id='y',title='Task',goal='Goal',acceptance='Evidence',not_before='2999-01-01T00:00:00Z'))

    def test_not_before_column_is_added_to_an_existing_queue(self):
        import sqlite3
        self.db.close()
        for suffix in ('','-wal','-shm'):
            (tasks.ROOT/('tasks.db'+suffix)).unlink(missing_ok=True)
        old=sqlite3.connect(tasks.ROOT/'tasks.db')
        old.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL, acceptance TEXT NOT NULL, priority INTEGER NOT NULL, dependencies TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0)")
        old.execute("INSERT INTO tasks(id,title,goal,acceptance,priority,dependencies,kind,state,created,updated) VALUES('legacy','T','G','A',1,'[]','plan','ready','t','t')")
        old.commit();old.close()
        self.db=tasks.connect()
        self.assertIsNone(self.db.execute("SELECT not_before FROM tasks WHERE id='legacy'").fetchone()[0])
        self.assertEqual(tasks.claim(self.db)['id'],'legacy')

    def test_transient_github_failures_offer_resume_with_saved_candidate(self):
        self.add('x');task=tasks.claim(self.db)
        root=tasks.ROOT/'work'/'x';root.mkdir(parents=True)
        (root/'candidate.json').write_text(json.dumps({'sha':'a'*40,'repo':task['repo'],'summary':'s','extra':{}}),encoding='utf-8')
        with patch.object(worker,'receipt') as receipt:
            worker.hand_off_failure(self.db,task,'github_publish',{'summary':'push failed'})
        self.assertIn('继续任务',receipt.call_args.args[3][0])
        row=self.db.execute("SELECT state,result FROM tasks WHERE id='x'").fetchone()
        self.assertEqual((row['state'],json.loads(row['result'])['head']),('blocked','a'*40))

if __name__=='__main__':unittest.main()
