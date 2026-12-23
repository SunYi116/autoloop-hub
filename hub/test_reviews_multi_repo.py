#!/usr/bin/env python3
"""Regression tests: `/autoloop revise` intake for more than one repository.

Owner review rows used to carry only a PR number, so `repo-a#16` and `repo-b#16` shared
review state, receipts and thread resolution. Each test pins one part of the per-repo contract.
"""
import contextlib
import io
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import reviews
import tasks

HUB = Path(__file__).resolve().parent
OTHER_REPO = 'example-org/second-repo'
HEAD = 'a' * 40


def events(output):
    for i, line in enumerate(lines := output.splitlines()):
        if line == '```agent-autoloop' and i + 1 < len(lines):
            return json.loads(lines[i + 1])['events']
    return []


class FakeGitHub:
    """Two repositories that both have an open PR #16 from the owner."""

    def __init__(self, owner):
        self.owner = owner
        self.calls = []

    def pr(self, repo, number=16, labels=('deliver', 'autofix')):
        return {'number': number, 'node_id': 'PR_' + repo, 'state': 'open', 'html_url': f'https://github.com/{repo}/pull/{number}',
                'head': {'sha': HEAD, 'repo': {'full_name': repo}, 'ref': 'feature'}, 'base': {'ref': 'main'},
                'user': {'login': self.owner}, 'labels': [{'name': x} for x in labels]}

    def __call__(self, path, repo=reviews.REPO):
        self.calls.append((repo, path.split('?')[0]))
        if path.startswith('pulls?'):
            return [self.pr(repo)]
        if path == 'pulls/16':
            return self.pr(repo)
        if path.startswith('issues/16/comments'):
            return [{'id': 9001 if repo == OTHER_REPO else 7001, 'user': {'login': self.owner},
                     'body': f'/autoloop revise {HEAD}\nRename the flag',
                     'html_url': f'https://github.com/{repo}/pull/16#issuecomment-1'}]
        if path.startswith(('pulls/16/reviews', 'pulls/16/comments')):
            return []
        raise AssertionError('unexpected GitHub read ' + repo + ' ' + path)


class ReviewsMultiRepoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [patch.object(tasks, 'ROOT', Path(self.tmp.name)),
                        patch.object(tasks, 'REPOSITORIES', (tasks.DEFAULT_REPO, OTHER_REPO))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def legacy_db(self, rows):
        """A tasks.db written before reviews.repo existed."""
        db = sqlite3.connect(Path(self.tmp.name) / 'tasks.db')
        db.execute('''CREATE TABLE reviews(id TEXT PRIMARY KEY, pr INTEGER NOT NULL, head TEXT NOT NULL,
                      body TEXT NOT NULL, url TEXT NOT NULL, state TEXT NOT NULL, updated TEXT NOT NULL)''')
        db.executemany('INSERT INTO reviews VALUES(?,?,?,?,?,?,?)', rows)
        db.commit()
        db.close()

    def test_migration_backfills_repo_from_each_row_url(self):
        self.legacy_db([
            ('issue-1', 16, HEAD, 'x', f'https://github.com/{tasks.DEFAULT_REPO}/pull/16#issuecomment-1', 'handled', 't'),
            ('inline-2', 16, HEAD, 'x', f'https://github.com/{OTHER_REPO}/pull/16#discussion_r2', 'pending', 't'),
            ('review-3', 4, HEAD, 'x', 'not-a-url', 'waiting', 't')])
        # A per-repo poller may open the database first; its target must not leak into old rows.
        with patch.object(tasks, 'DEFAULT_REPO', OTHER_REPO):
            db = tasks.connect()
        rows = dict(db.execute('SELECT id,repo FROM reviews').fetchall())
        self.assertEqual(rows['issue-1'], tasks.DEFAULT_REPO)
        self.assertEqual(rows['inline-2'], OTHER_REPO)
        self.assertEqual(rows['review-3'], reviews.hub_config.get_default_repo())
        db.close()
        db = tasks.connect()  # idempotent
        self.assertEqual(len(db.execute('SELECT * FROM reviews').fetchall()), 3)
        db.close()

    def test_same_pr_number_in_two_repos_keeps_separate_intake(self):
        fake = FakeGitHub(reviews.OWNER)
        with patch.object(reviews, 'api', fake), patch.object(reviews, 'settle_submitted') as settle:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                reviews.main(['--repo', OTHER_REPO])
            settle.assert_not_called()  # the default-repo poller owns cross-repo settlement
            other = events(out.getvalue())
            self.assertEqual({repo for repo, _ in fake.calls}, {OTHER_REPO})
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                reviews.main([])
            settle.assert_called_once()
            default = events(out.getvalue())
        self.assertEqual([e['subject'] for e in other], [f'{OTHER_REPO}#16'])
        self.assertEqual(json.loads(other[0]['detail'])['repo'], OTHER_REPO)
        self.assertEqual([e['subject'] for e in default], [f'{tasks.DEFAULT_REPO}#16'])
        db = tasks.connect()
        self.assertEqual(sorted(tuple(r) for r in db.execute('SELECT repo,pr FROM reviews')),
                         sorted([(tasks.DEFAULT_REPO, 16), (OTHER_REPO, 16)]))
        db.close()

    def test_receipts_and_task_updates_stay_in_their_repo(self):
        db = tasks.connect()
        with db:
            db.execute('INSERT INTO reviews(id,pr,head,body,url,state,updated,repo) VALUES(?,?,?,?,?,?,?,?)',
                       ('issue-7001', 16, HEAD, 'x', f'https://github.com/{tasks.DEFAULT_REPO}/pull/16#c', 'pending', 't',
                        tasks.DEFAULT_REPO))
            db.execute('INSERT INTO review_receipts(id,candidate,vm,summary) VALUES(?,?,?,?)', ('issue-7001', HEAD, 'vm-1', 's'))
        fake = FakeGitHub(reviews.OWNER)
        with patch.object(reviews, 'api', fake), patch.object(reviews, 'publish_receipt') as publish:
            reviews.reconcile(db, OTHER_REPO)
            publish.assert_not_called()
            self.assertEqual(fake.calls, [])
            reviews.reconcile(db, tasks.DEFAULT_REPO)
            publish.assert_called_once()
        self.assertEqual(db.execute('SELECT replied FROM review_receipts').fetchone()[0], 1)
        db.close()

    def test_unknown_repo_is_refused(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            reviews.main(['--repo', 'someone/else'])

    def test_static_guard_every_review_query_is_repo_scoped(self):
        source = (HUB / 'reviews.py').read_text(encoding='utf-8')
        for query in re.findall(r"(?:'''|\"\"\")(.*?)(?:'''|\"\"\")", source, re.S):
            if re.search(r'\bFROM reviews\b', query) and 'p.replied' in query:
                self.assertIn('r.repo=?', query,
                              'Scope every reviews/review_receipts join by r.repo=?: PR numbers repeat across repos.')
        self.assertNotRegex(source, r'INSERT INTO reviews VALUES',
                            'Name the columns in INSERT INTO reviews(...): the table gained a repo column.')
        self.assertNotRegex(source, r"\{REPO\}|'--repo',REPO|!=REPO",
                            'Use the per-run repo, not the module default REPO, inside reviews.py functions.')


if __name__ == '__main__':
    unittest.main()
