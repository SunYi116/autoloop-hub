#!/usr/bin/env python3
"""Validate the shared-memory source, then publish it to enrolled machines."""
import os
import argparse
import base64
import fcntl
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time

import shared_memory as memory

HUB = memory.HOME/'.local/bin/agent-autoloop'
SOURCE = memory.ROOT/'shared-memory/source'
RULES = memory.ROOT/'rules.json'
NODES = {
    'mac': ('mac-main', 'mac-connectivity', '同步共享记忆 · Mac'),
    'windows': ('windows-main', 'windows-connectivity', '同步共享记忆 · Windows'),
}
MAC_INSTALLER = os.path.expanduser('~/.agent-autoloop/bin/shared_memory.py')


def add_routes(rules, bundle):
    body = memory.encode(bundle)
    payload = base64.b64encode(body).decode()
    section = base64.b64encode(memory.section(bundle).encode()).decode()
    windows = Path(__file__).with_name('shared-memory-windows.ps1').read_text()
    # Compress the bundle to stay within the Windows command-line limit as documents grow.
    compressed = base64.b64encode(gzip.compress(body, mtime=0)).decode()
    windows = (windows.replace('__BUNDLE__', compressed)
               .replace('__HASH__', hashlib.sha256(body).hexdigest())
               .replace('__SECTION__',section))
    script = base64.b64encode(gzip.compress(windows.encode('utf-8'), mtime=0)).decode()
    loader = (
        "$ErrorActionPreference='Stop';"
        "$stream=[IO.MemoryStream]::new([Convert]::FromBase64String('"+script+"'));"
        "$gzip=[IO.Compression.GZipStream]::new($stream,[IO.Compression.CompressionMode]::Decompress);"
        "$reader=[IO.StreamReader]::new($gzip,[Text.Encoding]::UTF8);"
        "try{$script=$reader.ReadToEnd()}finally{$reader.Dispose();$gzip.Dispose();$stream.Dispose()};"
        "& ([ScriptBlock]::Create($script))"
    )
    commands = {
        'mac': ['/usr/bin/python3', MAC_INSTALLER, 'install', payload],
        'windows': ['powershell.exe','-NoProfile','-NonInteractive','-Command',loader],
    }
    if len(commands['windows'][-1])>30000:
        raise ValueError('Shared memory is too large for the Windows worker')
    rules['rules'] = [r for r in rules['rules'] if r.get('to') not in {'shared-memory-mac','shared-memory-windows'}]
    for node,(worker,anchor,label) in NODES.items():
        agent_id = 'shared-memory-'+node
        cwd = next(r['cwd'] for r in rules['rules'] if r['to']==anchor)
        rules['agents'][agent_id] = {
            'name': label+' · '+bundle['revision'], 'worker':worker, 'use':'command', 'command':commands[node], 'timeout':3,
        }
        rules['rules'].append({
            'name':label,'when':{'source':'local','types':['internal.memory.sync.'+node]},
            'to':agent_id,'cwd':cwd,'parallel':1,'tell':'never',
        })
    return rules


def publish(check_only):
    with (memory.ROOT/'shared-memory/publish.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        original = RULES.read_bytes()
        bundle = memory.compile_source(SOURCE)
        new = add_routes(json.loads(original),bundle)
        with tempfile.NamedTemporaryFile(dir=RULES.parent,suffix='.json') as stage:
            stage.write(json.dumps(new,ensure_ascii=False,indent=2).encode()+b'\n')
            stage.flush()
            subprocess.run([str(HUB),'check',stage.name],check=True)
            if check_only:
                print(bundle['revision'])
                return
            if RULES.read_bytes()!=original:
                raise RuntimeError('Autoloop rules changed while preparing memory')
            memory.install(bundle)
            if RULES.read_bytes()!=original:
                raise RuntimeError('Autoloop rules changed while installing memory')
            memory.atomic(RULES,Path(stage.name).read_bytes())
        print('Linux '+bundle['revision'],flush=True)
        expected = {'shared-memory-'+node: label+' · '+bundle['revision']
                    for node,(_,_,label) in NODES.items()}
        deadline = time.monotonic()+25
        while True:
            state = json.loads(subprocess.check_output([str(HUB),'status','--json'],timeout=8))
            names = {agent['id']:agent['name'] for agent in state['agents']}
            if all(names.get(key)==value for key,value in expected.items()):
                break
            if time.monotonic()>=deadline:
                raise RuntimeError('Waiting for the hub to reload the new memory revision')
            time.sleep(1)
        for _,_,label in NODES.values():
            subprocess.run([str(HUB),'run',label,'--subject','memory-'+bundle['revision'],
                            '--reason','同步共享记忆 '+bundle['revision']],check=True)


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--check',action='store_true')
    publish(parser.parse_args().check)
