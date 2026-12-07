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
DIRECTORY = 'gemini-exchange'
BRIDGE_TIMEOUT = 900
RECEIPT_BYTES = 285_000  # Reserve space for the ticket's task ID below the 300 KB transport limit.
OPTION_LABEL_LENGTH = 70
REPORT_MARKER = '<<<AUTOLOOP_REPORT>>>'
DECISION_MARKER = '<<<AUTOLOOP_DECISION>>>'
DENY = ['read_file(*)', 'write_file(*)', 'command(*)', 'mcp(*)',
        'read_url(*)', 'execute_url(*)', 'download_url(*)']


def plan(task_id, prompt, *, diagnostics, timeout=BRIDGE_TIMEOUT):
    ticket = uuid.uuid4().hex
    exchange = HOME / 'tasks' / DIRECTORY / ticket
    exchange.parent.mkdir(mode=0o700, exist_ok=True)
    exchange.mkdir(mode=0o700)
    request = {'task': task_id, 'prompt': prompt, 'expires': time.time() + timeout}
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
                                                   'format_reason': data.get('format_reason')}, ensure_ascii=False))
                return data
            runs = hub('/' + str(event))['runs']
            if runs and runs[-1].get('finishedAt') is not None and not result.is_file():
                break
            time.sleep(3)
    except (OSError, URLError, ValueError, KeyError):
        pass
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
    settings = json.dumps({'useG1Credits': False, 'permissions': {'deny': DENY}})
    prompt += ('\n返回下列两个区段，标记各占一行，不要把整个回复包进代码块。'
               f'\n{REPORT_MARKER}\nWrite the Markdown report here in the same language as the prompt/brief (English brief -> English report), keeping quotes and code blocks verbatim.'
               '选项的理由和后果也写在报告中。'
               f'\n{DECISION_MARKER}\n'
               '只写一个很短的 JSON 对象 {"question":"","options":[]}。确需本人决定时，question 写一个简洁问题（含 1 句推荐理由），'
               'options 写 2 至 3 个互异的按钮文案（推荐项放第 1 个并加前缀「（推荐）」），每项不超过 25 字。')
    with tempfile.TemporaryDirectory(prefix='autoloop-gemini-') as directory:
        try:
            result = subprocess.run(
                [str(Path.home()/'.local/bin/agy'), '--settings', settings, '--sandbox',
                 '--disable-slash-commands', '-p', prompt, '--output-format', 'json',
                 '--print-timeout', f'{wait}s'],
                cwd=directory, capture_output=True, text=True, timeout=wait + 8,
            )
        except subprocess.TimeoutExpired:
            return {'failure': 'timeout', 'elapsed': wait}
        except OSError:
            return {'failure': 'worker'}
    try:
        data = json.loads(result.stdout)
    except ValueError:
        data = {}
    if result.returncode or data.get('status') != 'SUCCESS':
        message = result.stderr + ' ' + str(data.get('error', ''))
        if re.search(r'429|resource.exhausted|quota|rate.limit', message, re.I):
            return {'failure': 'quota'}
        if re.search(r'authenticat|unauthoriz|not logged|401|login', message, re.I):
            return {'failure': 'login'}
        return {'failure': 'worker'}
    return parse_response(data)


def exchange_call(action, ticket, payload=None):
    # Use double-quoted $HOME so remote POSIX shell expands the remote user's home directory
    command = f'python3 "$HOME/.agent-autoloop/bin/gemini_bridge.py" {shlex.quote(action)} {shlex.quote(ticket)}'
    return subprocess.run(SSH + [command], input=payload, capture_output=True,
                          timeout=20, check=True).stdout


def mac_main():
    context = json.loads(Path(os.environ['AGENT_AUTOLOOP_CONTEXT']).read_text(encoding='utf-8'))
    event, = context['events']
    ticket = event['subject']
    if (event['source'] != 'local' or event['type'] != EVENT or event['id'] != ticket
            or not re.fullmatch(r'[a-f0-9]{32}', ticket)):
        raise ValueError('Invalid Gemini planning event')
    request = json.loads(exchange_call('take', ticket))
    wait = min(840, int(request['expires'] - time.time()) - 25)
    if wait < 15 or len(request['prompt'].encode()) > 90000:
        result = {'failure': 'worker'}
    else:
        result = run_gemini(request['prompt'], wait)
    result['task'] = request['task']
    exchange_call('put', ticket, json.dumps(result, ensure_ascii=False).encode())
    print('Gemini 规划结果已回传中台。')


if __name__ == '__main__':
    if sys.argv[1:] == ['mac']:
        mac_main()
    else:
        serve(*sys.argv[1:], directory=DIRECTORY)
