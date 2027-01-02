"""Send a planning brief to the Mac through the established hub and SSH."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from urllib.error import URLError

from claude_bridge import HOME, SSH, hub, serve

EVENT = 'internal.gemini.plan'
RULE = 'Gemini 规划执行'
ARBITER_EVENT = 'internal.gemini.arbiter'
ARBITER_RULE = 'Gemini 仲裁执行 · Mac'
DIRECTORY = 'gemini-exchange'
BRIDGE_TIMEOUT = 900
RECEIPT_BYTES = 285_000  # Reserve space for the ticket's task ID below the 300 KB transport limit.
OPTION_LABEL_LENGTH = 70
REPORT_MARKER = '<<<AUTOLOOP_REPORT>>>'
DECISION_MARKER = '<<<AUTOLOOP_DECISION>>>'
DENY = ['read_file(*)', 'write_file(*)', 'command(*)', 'mcp(*)',
        'read_url(*)', 'execute_url(*)', 'download_url(*)']


def _task_home(root=None):
    if root is not None:
        return Path(root) / 'tasks'
    return Path(os.environ.get('AUTOLOOP_TASK_HOME', str(HOME / 'tasks')))


def plan(task_id, prompt, *, diagnostics, timeout=BRIDGE_TIMEOUT):
    import shutil
    ticket = uuid.uuid4().hex
    exchange = _task_home() / DIRECTORY / ticket
    exchange.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    exchange.mkdir(mode=0o700)
    request = {'task': task_id, 'prompt': prompt, 'expires': time.time() + timeout, 'timeout_s': int(timeout)}
    (exchange / 'request.json').write_text(json.dumps(request, ensure_ascii=False), encoding='utf-8')
    try:
        response = hub('', {'id': ticket, 'type': EVENT, 'subject': ticket,
                            'summary': 'Gemini 规划 · ' + task_id})
        if RULE not in response.get('routed', []) or RULE in response.get('paused', []):
            return {'failure': 'worker'}
        event = int(response['event'])
        deadline = time.monotonic() + timeout
        result = exchange / 'result.json'
        while time.monotonic() < deadline:
            if result.is_file():
                data = json.loads(result.read_text(encoding='utf-8'))
                if data.get('task') != task_id:
                    return {'failure': 'format'}
                diagnostics.write_text(json.dumps({'ticket': ticket, 'event': event,
                                                   'conversation': data.get('conversation'),
                                                   'format_reason': data.get('format_reason')}, ensure_ascii=False), encoding='utf-8')
                return data
            runs = hub('/' + str(event))['runs']
            if runs and runs[-1].get('finishedAt') is not None and not result.is_file():
                break
            time.sleep(3)
        if result.is_file():
            data = json.loads(result.read_text(encoding='utf-8'))
            if data.get('task') != task_id:
                return {'failure': 'format'}
            return data
    except (OSError, URLError, ValueError, KeyError):
        pass
    finally:
        shutil.rmtree(exchange, ignore_errors=True)
    return {'failure': 'worker'}


def _recover_unescaped_report_json(text):
    """Recover {'report', 'question', 'options'} when a long Markdown report has an unescaped quote."""
    start, end = text.find('{'), text.rfind('}')
    if start == -1 or end <= start:
        return None
    body = text[start:end + 1]
    rm = re.match(r'^\{\s*"report"\s*:\s*"', body)
    qm = None
    for m in re.finditer(r'"\s*,\s*"question"\s*:', body):
        qm = m
    if not rm or not qm or qm.start() <= rm.end():
        return None
    tail = '{' + body[qm.start() + 1:].lstrip().lstrip(',')
    try:
        tail_obj = json.loads(tail)
    except ValueError:
        return None
    if not isinstance(tail_obj, dict) or 'question' not in tail_obj or 'options' not in tail_obj:
        return None
    raw_report = body[rm.end():qm.start()]
    # Unescape standard JSON string escapes safely without failing on bare quotes
    report = (
        raw_report
        .replace('\\\\', '\x00BSLASH\x00')
        .replace('\\"', '"')
        .replace('\\n', '\n')
        .replace('\\r', '\r')
        .replace('\\t', '\t')
        .replace('\x00BSLASH\x00', '\\')
    )
    return {'report': report, 'question': tail_obj['question'], 'options': tail_obj['options']}


def extract_response(text):
    report, separator, decision = text.partition('\n' + DECISION_MARKER + '\n')
    if separator and report.startswith(REPORT_MARKER + '\n'):
        # Keep Markdown verbatim. The decision occupies its own small JSON object.
        fields = json.loads(decision)
        if isinstance(fields, dict):
            return {**fields, 'report': report[len(REPORT_MARKER) + 1:]}
        raise ValueError('invalid_decision_section')
    candidates = [text]
    candidates.extend(reversed(re.findall(r'```json\s*(.*?)\s*```', text, re.DOTALL | re.IGNORECASE)))
    start, end = text.find('{'), text.rfind('}')
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            response = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(response, dict) and isinstance(response.get('report'), str) and 'question' in response:
            return response
    recovered = _recover_unescaped_report_json(text)
    if recovered is not None:
        return recovered
    raise ValueError('non_json_response')


def parse_response(data):
    conversation = data.get('conversation_id')

    def invalid(reason):
        return {'failure': 'format', 'format_reason': reason, 'conversation': conversation}

    response = data.get('response')
    if isinstance(response, str):
        try:
            response = extract_response(response.strip().removeprefix('\ufeff').strip())
        except ValueError:
            return invalid('unreadable_planning_reply')
    if not isinstance(response, dict):
        return invalid('expected_object')
    report = response.get('report')
    question = response.get('question')
    options = response.get('options')
    if not isinstance(report, str) or not report.strip() or not isinstance(question, str):
        return invalid('missing_report_or_question')

    question = question.strip()
    choices, labels = [], []
    if question:
        if not isinstance(options, list) or not 2 <= len(options) <= 3 or any(
            not isinstance(item, str) or not item.strip() for item in options
        ):
            return invalid('invalid_decision_options')
        choices = [item.strip() for item in options]
        if len(set(choices)) != len(choices):
            return invalid('duplicate_decision_options')
        if any(len(item.encode()) > 4000 for item in choices):
            return invalid('decision_option_too_large')
        for index, choice in enumerate(choices, 1):
            label = ' '.join(choice.split())
            if len(label) > OPTION_LABEL_LENGTH:
                prefix = f'选项 {index}｜'
                label = prefix + label[:OPTION_LABEL_LENGTH - len(prefix) - 1] + '…'
            labels.append(label)
        if len(set(labels)) != len(labels):
            labels = [f'选项 {index}｜{label[:62]}' for index, label in enumerate(labels, 1)]
    clipped_question = question[:599] + '…' if len(question) > 600 else question
    report = report.strip()
    appendix = ''
    if clipped_question != question or labels != choices:
        appendix = '\n\n## 决定原文\n\n' + question[:4000]
        appendix += ''.join(f'\n\n{index}. {option}' for index, option in enumerate(choices, 1))
    result = {'report': report + appendix, 'question': clipped_question, 'options': labels,
              'option_details': choices, 'conversation': conversation}
    if len(json.dumps(result, ensure_ascii=False).encode()) > RECEIPT_BYTES:
        warning = '\n\n（报告超过传输上限，已保留前段。）'
        low, high = 0, len(report)
        while low < high:
            middle = (low + high + 1) // 2
            result['report'] = report[:middle] + warning + appendix
            if len(json.dumps(result, ensure_ascii=False).encode()) <= RECEIPT_BYTES:
                low = middle
            else:
                high = middle - 1
        result['report'] = report[:low].rstrip() + warning + appendix
    return result


def run_gemini(prompt, wait):
    import shutil
    agy_bin = shutil.which('agy') or str(Path.home() / '.local/bin/agy')
    settings = json.dumps({'useG1Credits': False, 'permissions': {'deny': DENY}})
    prompt += ('\n返回下列两个区段，标记各占一行，不要把整个回复包进代码块。'
               f'\n{REPORT_MARKER}\nWrite the Markdown report here in the same language as the prompt/brief (English brief -> English report), keeping quotes and code blocks verbatim.'
               '选项的理由和后果也写在报告中。'
               f'\n{DECISION_MARKER}\n'
               '只写一个很短的 JSON 对象 {"question":"","options":[]}。确需本人决定时，question 写一个简洁问题（含 1 句推荐理由），'
               'options 写 2 至 3 个互异的按钮文案（推荐项放第 1 个并加前缀「（推荐）」），每项不超过 25 字。')
    cmd = [
        agy_bin, '--settings', settings, '--sandbox',
        '--disable-slash-commands', '-p', prompt, '--output-format', 'json',
        '--print-timeout', f'{wait}s',
    ]
    model = _load_local_agy_model()
    if model:
        cmd.extend(['--model', model])
    with tempfile.TemporaryDirectory(prefix='autoloop-gemini-') as directory:
        try:
            result = subprocess.run(
                cmd,
                cwd=directory, capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=wait + 8,
            )
        except subprocess.TimeoutExpired:
            return {'failure': 'timeout', 'elapsed': wait}
        except OSError:
            return {'failure': 'worker'}
    try:
        data = json.loads(result.stdout)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if result.returncode or data.get('status') != 'SUCCESS':
        message = (result.stderr or '') + ' ' + str(data.get('error', ''))
        if re.search(r'429|resource.exhausted|quota|rate.limit', message, re.I):
            return {'failure': 'quota'}
        if re.search(r'authenticat|unauthoriz|not logged|401|login|eligib', message, re.I):
            return {'failure': 'login'}
        return {'failure': 'worker'}
    return parse_response(data)


def _load_local_agy_model():
    cfg_p = Path.home() / '.agent-autoloop' / 'collab-config.json'
    if cfg_p.is_file():
        try:
            d = json.loads(cfg_p.read_text(encoding='utf-8'))
            m = str(((d.get('providers') or {}).get('agy_gemini') or {}).get('model') or '').strip()
            if m:
                return m
        except (OSError, ValueError):
            pass
    return ''


def run_gemini_raw(prompt, wait):
    """Run read-only sandboxed Gemini on Mac and return raw text response (for arbiter / advisor / coach)."""
    import shutil
    agy_bin = shutil.which('agy') or str(Path.home() / '.local/bin/agy')
    settings = json.dumps({'useG1Credits': False, 'permissions': {'deny': DENY}})
    cmd = [
        agy_bin, '--settings', settings, '--sandbox',
        '--disable-slash-commands', '-p', prompt, '--output-format', 'json',
        '--print-timeout', f'{wait}s',
    ]
    model = _load_local_agy_model()
    if model:
        cmd.extend(['--model', model])
    with tempfile.TemporaryDirectory(prefix='autoloop-gemini-raw-') as directory:
        try:
            result = subprocess.run(
                cmd,
                cwd=directory, capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=wait + 10,
            )
        except subprocess.TimeoutExpired:
            return {'failure': 'timeout', 'elapsed': wait}
        except OSError:
            return {'failure': 'worker'}
    try:
        data = json.loads(result.stdout)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if result.returncode or data.get('status') != 'SUCCESS':
        message = (result.stderr or '') + ' ' + str(data.get('error', ''))
        if re.search(r'429|resource.exhausted|quota|rate.limit', message, re.I):
            return {'failure': 'quota', 'error': message.strip()[:200]}
        if re.search(r'authenticat|unauthoriz|not logged|401|login|eligib', message, re.I):
            return {'failure': 'login', 'error': message.strip()[:200]}
        return {'failure': 'worker', 'error': message.strip()[:200]}
    text = str(data.get('response') or '').strip()[:120_000]
    if not text:
        return {'failure': 'worker', 'error': 'empty_response'}
    return {'status': 'ok', 'response': text, 'conversation': data.get('conversation_id')}


def ask_via_mac(prompt, *, timeout=120, root=None):
    """Hub-side synchronous raw Gemini call routed to `mac-main` via `internal.gemini.arbiter`."""
    import shutil
    ticket = uuid.uuid4().hex
    exchange = _task_home(root) / DIRECTORY / ticket
    exchange.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    exchange.mkdir(mode=0o700)
    wait_s = max(45, min(600, int(timeout)))
    request = {'task': 'raw-ask', 'mode': 'raw', 'prompt': prompt, 'expires': time.time() + wait_s, 'timeout_s': wait_s}
    (exchange / 'request.json').write_text(json.dumps(request, ensure_ascii=False), encoding='utf-8')
    try:
        response = hub('', {
            'id': ticket,
            'type': ARBITER_EVENT,
            'subject': ticket,
            'summary': 'Mac Gemini 协同调用',
        })
        if ARBITER_RULE not in response.get('routed', []) or ARBITER_RULE in response.get('paused', []):
            return False, '', 'mac_arbiter_rule_unrouted'
        event = int(response['event'])
        deadline = time.monotonic() + wait_s
        result_p = exchange / 'result.json'
        while time.monotonic() < deadline:
            if result_p.is_file():
                data = json.loads(result_p.read_text(encoding='utf-8'))
                if data.get('status') == 'ok' and str(data.get('response') or '').strip():
                    return True, str(data['response']).strip(), ''
                fail = str(data.get('failure') or '').strip()
                err = str(data.get('error') or '').strip()
                detail = f'{fail}:{err}' if fail and err else (fail or err or 'mac_gemini_failed')
                return False, '', detail
            runs = hub('/' + str(event))['runs']
            if runs and runs[-1].get('finishedAt') is not None and not result_p.is_file():
                break
            time.sleep(2)
        return False, '', 'mac_gemini_timeout'
    except (OSError, URLError, ValueError, KeyError) as exc:
        return False, '', f'mac_bridge_error:{type(exc).__name__}'
    finally:
        shutil.rmtree(exchange, ignore_errors=True)


def exchange_call(action, ticket, payload=None):
    # Use double-quoted $HOME so remote POSIX shell expands the remote user's home directory
    command = f'python3 "$HOME/.agent-autoloop/bin/gemini_bridge.py" {shlex.quote(action)} {shlex.quote(ticket)}'
    return subprocess.run(SSH + [command], input=payload, capture_output=True,
                          timeout=20, check=True).stdout


def mac_main():
    context = json.loads(Path(os.environ['AGENT_AUTOLOOP_CONTEXT']).read_text(encoding='utf-8'))
    event, = context['events']
    ticket = event['subject']
    if (event['source'] != 'local' or event['type'] not in (EVENT, ARBITER_EVENT) or event['id'] != ticket
            or not re.fullmatch(r'[a-f0-9]{32}', ticket)):
        raise ValueError('Invalid Gemini bridge event')
    request = json.loads(exchange_call('take', ticket))
    if isinstance(request.get('timeout_s'), (int, float)) and request['timeout_s'] > 0:
        wait = min(840, int(request['timeout_s']) - 15)
    else:
        wait = min(840, int(request['expires'] - time.time()) - 15)
    if wait < 15 or len(request['prompt'].encode()) > 90000:
        result = {'failure': 'worker'}
    elif request.get('mode') == 'raw':
        result = run_gemini_raw(request['prompt'], wait)
    else:
        result = run_gemini(request['prompt'], wait)
    result['task'] = request.get('task', 'raw-ask')
    exchange_call('put', ticket, json.dumps(result, ensure_ascii=False).encode())
    print('Gemini 结果已回传中台。')


if __name__ == '__main__':
    if sys.argv[1:] == ['mac']:
        mac_main()
    else:
        serve(*sys.argv[1:], directory=DIRECTORY)
