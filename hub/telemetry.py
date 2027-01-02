"""Local, credential-free workflow and model measurements."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time

import hub_config

ROOT = Path(os.environ.get('AUTOLOOP_TASK_HOME', str(hub_config.ROOT / 'tasks')))


def connect():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(ROOT/'telemetry.db', timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA busy_timeout=10000')
    db.executescript("""
    CREATE TABLE IF NOT EXISTS steps(
      id INTEGER PRIMARY KEY, task TEXT NOT NULL, attempt INTEGER NOT NULL,
      stage TEXT NOT NULL, at REAL NOT NULL, model TEXT);
    CREATE TABLE IF NOT EXISTS calls(
      id INTEGER PRIMARY KEY, route TEXT NOT NULL, model TEXT NOT NULL, task TEXT,
      started REAL NOT NULL, ended REAL, input INTEGER, output INTEGER, status INTEGER);
    CREATE INDEX IF NOT EXISTS calls_started ON calls(started);
    CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, at REAL NOT NULL);
    """)
    if not db.execute("SELECT 1 FROM metadata WHERE key='start'").fetchone():
        db.execute("INSERT OR IGNORE INTO metadata VALUES('start',?)", (time.time(),))
        db.commit()
    return db


def write(sql, args):
    try:
        with closing(connect()) as db, db:
            return db.execute(sql, args).lastrowid
    except (sqlite3.Error, OSError):
        return None


def step(task, stage, model=None):
    if 'id' not in task.keys():
        return
    write('INSERT INTO steps(task,attempt,stage,at,model) VALUES(?,?,?,?,?)',
          (task['id'], task['attempts']+1, stage, time.time(), model))


def start(route, model, task=None):
    return write('INSERT INTO calls(route,model,task,started) VALUES(?,?,?,?)',
                 (route, model, task, time.time()))


def finish(identity, usage=None, status=None):
    if identity is None:
        return
    usage = usage or {}
    values = [usage.get(key) for key in ('input', 'output')]
    values = [value if type(value) is int and value >= 0 else None for value in values]
    write('UPDATE calls SET ended=?, input=?, output=?, status=? WHERE id=?',
          (time.time(), *values, status, identity))
