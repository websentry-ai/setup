"""Every shipped hook, run as its editor runs it against a recording server, sends the gateway a `transfer` block.

The ssh config is passed with -F: ssh reads ~/.ssh/config from the account's real home, which a sandboxed $HOME does
not move. Set UNBOUND_TRANSFER_E2E_OUT to a folder to keep each hook's turn-log body there as <tool>.json.
"""

import base64
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from tests.conftest import REPO

HOOKS = {
    'claude-code': REPO / 'claude-code' / 'hooks' / 'unbound.py',
    'cursor': REPO / 'cursor' / 'unbound.py',
    'copilot': REPO / 'copilot' / 'hooks' / 'unbound.py',
    'codex': REPO / 'codex' / 'hooks' / 'unbound.py',
    'augment': REPO / 'augment' / 'hooks' / 'unbound.py',
}
PI_BUNDLE = REPO / 'pi' / 'index.js'
# Where each agent's end-of-turn log goes.
TURN_LOG_PATHS = {
    'claude-code': '/v1/hooks/claude',
    'cursor': '/v1/hooks/cursor',
    'copilot': '/v1/hooks/copilot',
    'codex': '/v1/hooks/codex',
    'augment': '/v1/hooks/augment',
    'pi': '/v1/hooks/pi',
}
KEY = 'test-key'
SECRET = 'SECRET-ROW-123'
COMMAND = 'scp -F backup.conf customers.sql backup:/srv'
EXPECTED = {'tool': 'scp', 'endpoints': [
    {'direction': 'out', 'host': 'backup', 'resolved_host': '10.0.4.12', 'address': 'private'}]}
SSH_CONFIG = 'Host backup\n  HostName 10.0.4.12\n'
# Every proxy points at a closed port, so anything but the capture server fails instead of leaving the machine.
DEAD = 'http://127.0.0.1:9'

pytestmark = pytest.mark.skipif(not os.path.isfile('/usr/bin/ssh'), reason='needs the system ssh')


class Capture:
    """A gateway stand-in on 127.0.0.1 that keeps every request and allows every check."""

    def __init__(self):
        self.requests, self.lock = [], threading.Lock()
        capture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                # Lets the Pi driver wait for the turn log, which pi posts after agent_end returns.
                url = urlparse(self.path)
                wanted = parse_qs(url.query).get('path', [''])[0]
                with capture.lock:
                    n = sum(1 for r in capture.requests if r['path'] == wanted)
                self._reply({'n': n})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
                with capture.lock:
                    capture.requests.append({'path': urlparse(self.path).path, 'headers': dict(self.headers.items()),
                                             'raw': raw.decode('utf-8', 'replace'), 'body': body})
                reply = {'decision': 'allow', 'policy_check_failure_action': 'allow'} if 'pretool' in self.path else {}
                # Like the real gateway, a policy pull answers with the tool list (none here).
                if reply and isinstance(body, dict) and body.get('pull_policies'):
                    reply['tools_to_check'] = []
                self._reply(reply)

            def _reply(self, payload):
                data = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = 'http://127.0.0.1:%d' % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def bodies(self, path):
        with self.lock:
            return [r['body'] for r in self.requests if r['path'] == path]

    def everything(self):
        """Every path, header and body received, as one text, for the privacy checks."""
        with self.lock:
            return json.dumps([[r['path'], r['headers'], r['raw']] for r in self.requests])

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def gateway():
    capture = Capture()
    yield capture
    capture.close()


@pytest.fixture
def sandbox(tmp_path):
    home, project, tmp = tmp_path / 'home', tmp_path / 'project', tmp_path / 'tmp'
    for folder in (home / '.ssh', project, tmp):
        folder.mkdir(parents=True)
    (home / '.ssh' / 'config').write_text(SSH_CONFIG)
    (home / '.unbound').mkdir()
    (home / '.unbound' / 'config.json').write_text(json.dumps({'api_key': KEY}))
    (project / 'backup.conf').write_text(SSH_CONFIG)
    (project / 'customers.sql').write_text(SECRET + '\n')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    return {'root': tmp_path, 'home': home, 'project': project, 'tmp': tmp, 'bin': bin_dir}


def hook_env(sandbox, gateway):
    env = {
        'HOME': str(sandbox['home']),
        'USER': os.environ.get('USER', 'tester'),
        'PATH': str(sandbox['bin']) + ':/usr/bin:/bin:/usr/sbin:/sbin',
        'TMPDIR': str(sandbox['tmp']),
        'UNBOUND_GATEWAY_URL': gateway.url,
        'NO_PROXY': '127.0.0.1,localhost',
        'no_proxy': '127.0.0.1,localhost',
    }
    for name in ('http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'all_proxy'):
        env[name] = DEAD
    for name in ('UNBOUND_DEVICE_TOKEN', 'UNBOUND_PI_API_KEY'):
        env[name] = KEY
    return env


def fire(tool, event, env, cwd):
    """One hook invocation, as the editor makes it: the event on stdin, the answer on stdout."""
    result = subprocess.run([sys.executable, str(HOOKS[tool])], input=json.dumps(event), capture_output=True,
                            text=True, timeout=90, env=env, cwd=str(cwd))
    assert result.returncode == 0, '%s %s exited %d: %s' % (tool, event.get('hook_event_name'), result.returncode,
                                                            result.stderr[-600:])
    if result.stdout.strip():
        answer = json.loads(result.stdout)
        assert answer.get('decision') not in ('block', 'deny'), answer
        assert answer.get('permission') != 'deny', answer
    return result


def stamp(offset=0.0):
    return (datetime.now(timezone.utc) + timedelta(seconds=offset)).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'


def write_jsonl(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(line) + '\n' for line in lines))
    return str(path)


def tool_entries(body):
    return [entry for message in (body or {}).get('messages', []) if isinstance(message, dict)
            for entry in message.get('tool_use') or []]


def command_of(entry):
    tool_input = entry.get('tool_input')
    return entry.get('command') or (tool_input.get('command') if isinstance(tool_input, dict) else None)


def turn_log(gateway, tool, wait=5.0):
    """The one turn-log body the hook sent; a hook that posts its turn log twice fails here."""
    deadline = time.monotonic() + wait
    while not gateway.bodies(TURN_LOG_PATHS[tool]) and time.monotonic() < deadline:
        time.sleep(0.05)
    bodies = gateway.bodies(TURN_LOG_PATHS[tool])
    assert bodies, '%s posted no turn log; got %s' % (tool, sorted({r['path'] for r in gateway.requests}))
    assert len(bodies) == 1, '%s posted its turn log %d times' % (tool, len(bodies))
    return bodies[0]


def keep(tool, body):
    out = os.environ.get('UNBOUND_TRANSFER_E2E_OUT')
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        (Path(out) / ('%s.json' % tool)).write_text(json.dumps(body, indent=2) + '\n')


def assert_private(gateway, *needles):
    seen = gateway.everything()
    for needle in (SECRET,) + needles:
        assert needle not in seen, '%r reached the gateway' % needle


# --- One shell call per agent, through the events that agent fires -----------------------------------------------


def run_claude(sandbox, env, command=COMMAND, failed=False, tool='Bash'):
    session, project = str(uuid.uuid4()), str(sandbox['project'])
    transcript = sandbox['home'] / '.claude' / 'projects' / 'project' / ('%s.jsonl' % session)
    base = {'session_id': session, 'transcript_path': str(transcript), 'cwd': project, 'permission_mode': 'default'}
    prompt = 'copy the customers table to the backup host'
    fire('claude-code', {**base, 'hook_event_name': 'UserPromptSubmit', 'prompt': prompt}, env, project)
    tool_input = {'command': command, 'description': 'Copy the dump to the backup host'}
    call = {**base, 'tool_name': tool, 'tool_input': tool_input, 'tool_use_id': 'toolu_01E2E'}
    fire('claude-code', {**call, 'hook_event_name': 'PreToolUse'}, env, project)
    if failed:
        fire('claude-code', {**call, 'hook_event_name': 'PostToolUseFailure',
                             'error': 'Exit code 1\nssh: connect to host 10.0.4.12 port 22: Operation timed out\r\n'
                                      'lost connection', 'is_interrupt': False}, env, project)
    else:
        fire('claude-code', {**call, 'hook_event_name': 'PostToolUse', 'tool_response': {
            'stdout': '', 'stderr': '', 'interrupted': False, 'isImage': False}}, env, project)
    write_jsonl(transcript, [
        {'type': 'user', 'sessionId': session, 'cwd': project, 'timestamp': stamp(1),
         'uuid': 'u1', 'message': {'role': 'user', 'content': prompt}},
        {'type': 'assistant', 'sessionId': session, 'cwd': project, 'timestamp': stamp(2), 'uuid': 'a1',
         'message': {'id': 'msg_1', 'role': 'assistant', 'model': 'claude-sonnet-4-5', 'content': [
             {'type': 'tool_use', 'id': 'toolu_01E2E', 'name': tool, 'input': tool_input}],
             'usage': {'input_tokens': 10, 'output_tokens': 5}}},
        {'type': 'user', 'sessionId': session, 'cwd': project, 'timestamp': stamp(3), 'uuid': 'u2',
         'message': {'role': 'user', 'content': [
             {'type': 'tool_result', 'tool_use_id': 'toolu_01E2E', 'content': '', 'is_error': failed}]}},
        {'type': 'assistant', 'sessionId': session, 'cwd': project, 'timestamp': stamp(4), 'uuid': 'a2',
         'message': {'id': 'msg_2', 'role': 'assistant', 'model': 'claude-sonnet-4-5', 'content': [
             {'type': 'text', 'text': 'Copied the dump to backup.'}], 'usage': {'input_tokens': 12, 'output_tokens': 7}}},
    ])
    fire('claude-code', {**base, 'hook_event_name': 'Stop', 'stop_hook_active': False,
                         'last_assistant_message': 'Copied the dump to backup.'}, env, project)


def run_cursor(sandbox, env, command=COMMAND):
    project = str(sandbox['project'])
    base = {'conversation_id': str(uuid.uuid4()), 'generation_id': str(uuid.uuid4()), 'model': 'claude-4.5-sonnet',
            'cursor_version': '2.0.77', 'workspace_roots': [project], 'user_email': 'dev@example.com',
            'transcript_path': None}
    fire('cursor', {**base, 'hook_event_name': 'beforeSubmitPrompt',
                    'prompt': 'copy the customers table to the backup host', 'attachments': []}, env, project)
    shell = {'tool_name': 'Shell', 'tool_input': {'command': command, 'cwd': project}, 'tool_use_id': 'call_e2e'}
    fire('cursor', {**base, **shell, 'hook_event_name': 'preToolUse'}, env, project)
    fire('cursor', {**base, 'hook_event_name': 'beforeShellExecution', 'command': command, 'cwd': project}, env, project)
    fire('cursor', {**base, 'hook_event_name': 'afterShellExecution', 'command': command, 'cwd': project,
                    'output': '', 'duration': 412}, env, project)
    fire('cursor', {**base, **shell, 'hook_event_name': 'postToolUse', 'tool_output': '', 'duration': 412},
         env, project)
    fire('cursor', {**base, 'hook_event_name': 'afterAgentResponse', 'text': 'Copied the dump to backup.'}, env, project)
    fire('cursor', {**base, 'hook_event_name': 'stop', 'status': 'completed', 'loop_count': 0}, env, project)


def run_copilot(sandbox, env, command=COMMAND, tool='bash'):
    session, project = str(uuid.uuid4()), str(sandbox['project'])
    events = sandbox['home'] / '.copilot' / 'session-state' / session / 'events.jsonl'
    base = {'session_id': session, 'cwd': project, 'transcript_path': str(events)}
    prompt = 'copy the customers table to the backup host'
    write_jsonl(events, [
        {'type': 'session.start', 'id': 'e0', 'timestamp': stamp(), 'data': {'sessionId': session}},
        {'type': 'user.message', 'id': 'e1', 'timestamp': stamp(), 'data': {'content': prompt}},
    ])
    fire('copilot', {**base, 'hook_event_name': 'UserPromptSubmit', 'prompt': prompt, 'timestamp': stamp()},
         env, project)
    call = {'tool_name': tool, 'tool_input': {'command': command, 'description': 'Copy the dump'}}
    fire('copilot', {**base, **call, 'hook_event_name': 'PreToolUse'}, env, project)
    fire('copilot', {**base, **call, 'hook_event_name': 'PostToolUse', 'tool_response': {'output': ''}}, env, project)
    arguments = {'command': command, 'description': 'Copy the dump'}
    with open(events, 'a') as f:
        for line in [
            {'type': 'assistant.message', 'id': 'e2', 'timestamp': stamp(1), 'data': {
                'content': '', 'model': 'claude-sonnet-4.5',
                'toolRequests': [{'toolCallId': 'call_e2e', 'name': tool, 'arguments': arguments}]}},
            {'type': 'tool.execution_start', 'id': 'e3', 'timestamp': stamp(1),
             'data': {'toolCallId': 'call_e2e', 'toolName': tool, 'arguments': arguments}},
            {'type': 'tool.execution_complete', 'id': 'e4', 'timestamp': stamp(2),
             'data': {'toolCallId': 'call_e2e', 'success': True, 'result': {'content': '<exited with exit code 0>'}}},
            {'type': 'assistant.message', 'id': 'e5', 'timestamp': stamp(3),
             'data': {'content': 'Copied the dump to backup.', 'model': 'claude-sonnet-4.5'}},
        ]:
            f.write(json.dumps(line) + '\n')
    fire('copilot', {**base, 'hook_event_name': 'Stop', 'stop_hook_active': False}, env, project)


def run_codex(sandbox, env, command=COMMAND, extra_arguments=None):
    session, project = str(uuid.uuid4()), str(sandbox['project'])
    rollout = sandbox['home'] / '.codex' / 'sessions' / '2026' / '10' / '28' / ('rollout-%s.jsonl' % session)
    base = {'session_id': session, 'transcript_path': str(rollout), 'cwd': project, 'model': 'gpt-5-codex',
            'permission_mode': 'default'}
    prompt = 'copy the customers table to the backup host'
    write_jsonl(rollout, [{'timestamp': stamp(-5), 'type': 'session_meta',
                           'payload': {'id': session, 'cwd': project, 'originator': 'codex_cli_rs'}}])
    fire('codex', {**base, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 'turn-1', 'prompt': prompt}, env, project)
    time.sleep(0.01)
    call = {'tool_name': 'Bash', 'tool_input': {'command': command}, 'tool_use_id': 'call_e2e', 'turn_id': 'turn-1'}
    fire('codex', {**base, **call, 'hook_event_name': 'PreToolUse'}, env, project)
    output = ('Chunk ID: 1a2b3c\nWall time: 0.4 seconds\nProcess exited with code 0\nOriginal token count: 0\n'
              'Output:\n')
    fire('codex', {**base, **call, 'hook_event_name': 'PostToolUse', 'tool_response': output}, env, project)
    with open(rollout, 'a') as f:
        for line in [
            {'timestamp': stamp(1), 'type': 'response_item', 'payload': {
                'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': prompt}]}},
            {'timestamp': stamp(2), 'type': 'response_item', 'payload': {
                'type': 'function_call', 'name': 'exec_command', 'call_id': 'call_e2e',
                'arguments': json.dumps({'cmd': command, 'workdir': project, **(extra_arguments or {})})}},
            {'timestamp': stamp(3), 'type': 'response_item', 'payload': {
                'type': 'function_call_output', 'call_id': 'call_e2e', 'output': output}},
            {'timestamp': stamp(4), 'type': 'response_item', 'payload': {
                'type': 'message', 'role': 'assistant',
                'content': [{'type': 'output_text', 'text': 'Copied the dump to backup.'}]}},
            {'timestamp': stamp(4), 'type': 'event_msg', 'payload': {
                'type': 'token_count', 'info': {'last_token_usage': {
                    'input_tokens': 10, 'cached_input_tokens': 0, 'output_tokens': 5, 'total_tokens': 15}}}},
        ]:
            f.write(json.dumps(line) + '\n')
    fire('codex', {**base, 'hook_event_name': 'Stop', 'turn_id': 'turn-1', 'stop_hook_active': False,
                   'last_assistant_message': 'Copied the dump to backup.'}, env, project)


def run_augment(sandbox, env, command=COMMAND):
    conversation, project = str(uuid.uuid4()), str(sandbox['project'])
    base = {'conversation_id': conversation, 'workspace_roots': [project],
            'context': {'userEmail': 'dev@example.com'}}
    call = {'tool_name': 'launch-process', 'tool_use_id': 'toolu_aug_e2e',
            'tool_input': {'command': command, 'wait': True, 'max_wait_seconds': 60, 'cwd': project}}
    fire('augment', {**base, **call, 'hook_event_name': 'PreToolUse'}, env, project)
    fire('augment', {**base, **call, 'hook_event_name': 'PostToolUse', 'tool_error': None, 'file_changes': [],
                     'tool_output': 'Here are the results from executing the command.\n<return-code>\n0\n'
                                    '</return-code>\n<output>\n\n</output>'}, env, project)
    fire('augment', {**base, 'hook_event_name': 'Stop', 'agent_stop_cause': 'end_turn', 'conversation': {
        'userPrompt': 'copy the customers table to the backup host',
        'agentTextResponse': 'Copied the dump to backup.'}}, env, project)


PI_DRIVER = r'''
import { pathToFileURL } from "node:url";
const [, , bundle, cwd, command, gateway, tool = "bash"] = process.argv;
const handlers = new Map();
const pi = { on(name, fn) { handlers.set(name, fn); return () => {}; } };
const { default: extension } = await import(pathToFileURL(bundle).href);
await extension(pi);
const ctx = {
  cwd, mode: "tui", hasUI: true, signal: new AbortController().signal,
  sessionManager: { getSessionId: () => "pi-e2e-session" },
  model: { id: "claude-sonnet-4-5", provider: "anthropic" },
  ui: { confirm: async () => true, notify() {}, select: async () => undefined, input: async () => undefined,
        setStatus() {} },
};
const call = { type: "tool_call", toolName: tool, toolCallId: "toolu_pi_e2e", input: { command } };
const answers = [];
answers.push(await handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx));
answers.push(await handlers.get("input")({ type: "input", text: "copy the customers table to the backup host",
                                           source: "interactive" }, ctx));
answers.push(await handlers.get("tool_call")(call, ctx));
answers.push(await handlers.get("tool_result")({ type: "tool_result", toolCallId: call.toolCallId, toolName: tool,
  input: { command }, content: [{ type: "text", text: "" }], isError: false }, ctx));
answers.push(handlers.get("agent_end")({ type: "agent_end", messages: [
  { role: "assistant", content: [{ type: "toolCall", id: call.toolCallId, name: tool, arguments: { command } }] },
  { role: "toolResult", toolCallId: call.toolCallId, toolName: tool, content: [{ type: "text", text: "" }],
    isError: false },
  { role: "assistant", content: [{ type: "text", text: "Copied the dump to backup." }] },
] }, ctx));
const deadline = Date.now() + 15000;
while (Date.now() < deadline) {
  const seen = await (await fetch(`${gateway}/__count?path=/v1/hooks/pi`)).json();
  if (seen.n > 0) break;
  await new Promise((done) => setTimeout(done, 50));
}
process.stdout.write(JSON.stringify(answers));
process.exit(0);
'''


def run_pi(sandbox, env, command=COMMAND, tool='bash'):
    node = shutil.which('node') or shutil.which('node', path='/opt/homebrew/bin:/usr/local/bin')
    if not node:
        pytest.skip('needs node to load the Pi extension')
    driver = sandbox['root'] / 'pi-driver.mjs'
    driver.write_text(PI_DRIVER)
    result = subprocess.run([node, str(driver), str(PI_BUNDLE), str(sandbox['project']), command,
                             env['UNBOUND_GATEWAY_URL'], tool], capture_output=True, text=True, timeout=60, env=env,
                            cwd=str(sandbox['project']))
    assert result.returncode == 0, result.stderr[-800:]
    for answer in json.loads(result.stdout):
        assert not (isinstance(answer, dict) and answer.get('block')), answer


RUNS = {'claude-code': run_claude, 'cursor': run_cursor, 'copilot': run_copilot, 'codex': run_codex,
        'augment': run_augment, 'pi': run_pi}


@pytest.mark.parametrize('tool', sorted(RUNS))
def test_the_real_hook_sends_where_the_transfer_went(tool, sandbox, gateway):
    RUNS[tool](sandbox, hook_env(sandbox, gateway))
    body = turn_log(gateway, tool)
    keep(tool, body)
    calls = [entry for entry in tool_entries(body) if command_of(entry) == COMMAND]
    assert len(calls) == 1, 'expected the scp call once in %s, got %s' % (tool, json.dumps(tool_entries(body)))
    assert calls[0].get('transfer') == EXPECTED, json.dumps(calls[0], indent=2)
    assert_private(gateway)


@pytest.mark.parametrize('tool', sorted(RUNS))
def test_the_real_hook_sends_the_server_a_plain_ssh_logs_into(tool, sandbox, gateway):
    command = 'ssh -F backup.conf backup uptime'
    RUNS[tool](sandbox, hook_env(sandbox, gateway), command=command)
    calls = [entry for entry in tool_entries(turn_log(gateway, tool)) if command_of(entry) == command]
    assert len(calls) == 1, json.dumps(tool_entries(turn_log(gateway, tool)))
    # No direction: the ssh login moved no data, but its nickname still names a real server.
    assert calls[0].get('transfer') == {'tool': 'ssh', 'endpoints': [
        {'host': 'backup', 'resolved_host': '10.0.4.12', 'address': 'private'}]}, json.dumps(calls[0], indent=2)
    assert_private(gateway)


def test_claude_a_failed_bash_call_is_logged_once_with_its_transfer(sandbox, gateway):
    run_claude(sandbox, hook_env(sandbox, gateway), failed=True)
    body = turn_log(gateway, 'claude-code')
    calls = [entry for entry in tool_entries(body) if command_of(entry) == COMMAND]
    assert len(calls) == 1, json.dumps(tool_entries(body), indent=2)
    assert calls[0].get('transfer') == EXPECTED, json.dumps(calls[0], indent=2)
    assert_private(gateway)


def test_claude_never_sends_what_curlrc_holds(sandbox, gateway):
    # A ~/.curlrc with an option outside the safe ones may send the upload anywhere, so the hook claims no destination
    # for it; whatever it does, the login in it never leaves the machine, in the turn log or anywhere else.
    (sandbox['home'] / '.curlrc').write_text('user = admin:hunter2\n')
    command = 'curl -T customers.sql https://files.example.com/up'
    run_claude(sandbox, hook_env(sandbox, gateway), command=command)
    body = turn_log(gateway, 'claude-code')
    calls = [entry for entry in tool_entries(body) if command_of(entry) == command]
    assert len(calls) == 1, json.dumps(tool_entries(body), indent=2)
    assert 'transfer' not in calls[0], json.dumps(calls[0], indent=2)
    assert_private(gateway, 'hunter2', base64.b64encode(b'admin:hunter2').decode())


# PowerShell shapes the Copilot CLI's PowerShell tool runs, each reaching the backup host's literal address.
POWERSHELL_SHAPES = {
    '$r = Invoke-RestMethod -Uri https://10.0.4.12/api -Method Post -Body $body; $r.id': 'out',
    'try { Invoke-WebRequest -Uri https://10.0.4.12/a.zip -OutFile a.zip } catch { exit 1 }': 'in',
    'Invoke-RestMethod -Headers @{Authorization="Bearer $t"; Accept="application/json"} -Uri https://10.0.4.12/api':
        'in',
    'Get-ChildItem *.sql | ForEach-Object { iwr https://10.0.4.12/up -InFile $_.FullName -Method Put }': 'out',
    '($resp = Invoke-RestMethod -Uri https://10.0.4.12/api -Method Post -Body $body).id': 'out',
    '$x=@{}; Invoke-RestMethod -Uri https://10.0.4.12/up -Method Post -InFile .env @x': 'out',
}


# Each agent's PowerShell tool, by the name it reports.
POWERSHELL_TOOLS = {'copilot': 'powershell', 'claude-code': 'PowerShell', 'pi': 'powershell'}


@pytest.mark.parametrize('agent', sorted(POWERSHELL_TOOLS))
@pytest.mark.parametrize('script', sorted(POWERSHELL_SHAPES))
def test_a_powershell_tools_web_calls_send_where_they_went(script, agent, sandbox, gateway):
    RUNS[agent](sandbox, hook_env(sandbox, gateway), command=script, tool=POWERSHELL_TOOLS[agent])
    body = turn_log(gateway, agent)
    # The turn's one shell call; Pi logs it with a bearer token redacted.
    calls = [entry for entry in tool_entries(body) if command_of(entry)]
    assert len(calls) == 1, json.dumps(tool_entries(body), indent=2)
    endpoint = {'direction': POWERSHELL_SHAPES[script], 'host': '10.0.4.12', 'resolved_host': '10.0.4.12',
                'address': 'private'}
    assert calls[0].get('transfer') == {'tool': 'powershell', 'endpoints': [endpoint]}, json.dumps(calls[0], indent=2)
    assert_private(gateway)


# A script block only stored may never run, so where it sends has no direction until the command runs it; an exit in a
# catch block may not run, so the call after it is read; a comment is not read; and a block set again before it is run,
# or run on another machine, has no direction.
POWERSHELL_BLOCKS = {
    '$upload = { iwr https://10.0.4.12/up -InFile customers.sql -Method Put }': [('', '10.0.4.12')],
    '$upload = { iwr https://10.0.4.12/up -InFile customers.sql -Method Put }; & $upload': [('out', '10.0.4.12')],
    'irm https://10.0.4.12/a  # later: { irm https://10.0.4.13/b -InFile s }': [('in', '10.0.4.12')],
    '$up = { iwr https://10.0.4.12/a -InFile a -Method Put }; $up = { iwr https://10.0.4.13/b -InFile b -Method Put }; '
    '& $up': [('', '10.0.4.12'), ('out', '10.0.4.13')],
    'Invoke-Command -ComputerName db1 -ScriptBlock { iwr https://10.0.4.12/up -InFile a -Method Put }':
        [('', '10.0.4.12')],
    'Invoke-Command -ScriptBlock { iwr https://10.0.4.12/up -InFile a -Method Put } -ComputerName db1':
        [('', '10.0.4.12')],
    'Write-Host "a`" #"; irm https://10.0.4.12/up -InFile customers.sql': [('out', '10.0.4.12')],
    'try { irm https://10.0.4.12/a } catch { exit 1 }; irm https://10.0.4.13/b -Method Post -Body $b':
        [('in', '10.0.4.12'), ('out', '10.0.4.13')],
}


@pytest.mark.parametrize('script', sorted(POWERSHELL_BLOCKS))
def test_copilot_powershell_reads_a_script_block_only_where_it_may_run(script, sandbox, gateway):
    run_copilot(sandbox, hook_env(sandbox, gateway), command=script, tool='powershell')
    body = turn_log(gateway, 'copilot')
    calls = [entry for entry in tool_entries(body) if command_of(entry) == script]
    assert len(calls) == 1, json.dumps(tool_entries(body), indent=2)
    endpoints = [(e.get('direction', ''), e['host']) for e in (calls[0].get('transfer') or {}).get('endpoints', [])]
    assert endpoints == POWERSHELL_BLOCKS[script], json.dumps(calls[0], indent=2)
    assert_private(gateway)


# Not a real password; it only has to sit where sshpass takes one.
SSHPASS_PASSWORD = 'hunter2-' + 'Zq8xLm'


def _ssh_spy(sandbox):
    """An ssh first on PATH that logs each argv, then runs the real one, so what the hook passes ssh -G can be read."""
    log = sandbox['root'] / 'ssh-argv.log'
    spy = sandbox['bin'] / 'ssh'
    spy.write_text('#!/bin/sh\nprintf \'%%s\\n\' "$*" >> \'%s\'\nexec /usr/bin/ssh "$@"\n' % log)
    spy.chmod(0o755)
    return log


def _hook_files_text(sandbox, ours):
    """Every file under the sandbox but the ones the test wrote itself, as one text."""
    texts = []
    for path in sandbox['root'].rglob('*'):
        if path.is_file() and path not in ours and '.copilot' not in path.parts and '.claude' not in path.parts:
            texts.append(path.read_text(errors='replace'))
    return '\n'.join(texts)


@pytest.mark.parametrize('tool', sorted(RUNS))
@pytest.mark.parametrize('options', ['-p ' + SSHPASS_PASSWORD, '-p' + SSHPASS_PASSWORD, '-e', '-f pw.txt', '-d 3',
                                     '-P assword: -p ' + SSHPASS_PASSWORD])
def test_an_sshpass_copy_sends_where_it_went_and_never_its_password(tool, options, sandbox, gateway):
    command = 'sshpass %s %s' % (options, COMMAND)
    (sandbox['project'] / 'pw.txt').write_text(SSHPASS_PASSWORD + '\n')
    argv_log = _ssh_spy(sandbox)
    RUNS[tool](sandbox, {**hook_env(sandbox, gateway), 'SSHPASS': SSHPASS_PASSWORD}, command=command)
    body = turn_log(gateway, tool)
    calls = [entry for entry in tool_entries(body) if command_of(entry) == command]
    assert len(calls) == 1, json.dumps(tool_entries(body), indent=2)
    assert calls[0].get('transfer') == EXPECTED, json.dumps(calls[0], indent=2)
    # The command is logged as the agent ran it; past that, the password reaches no request, ssh -G call or file.
    assert SSHPASS_PASSWORD not in gateway.everything().replace(command, '')
    ssh_calls = argv_log.read_text() if argv_log.exists() else ''
    assert ssh_calls.startswith('-G'), ssh_calls
    assert SSHPASS_PASSWORD not in ssh_calls
    ours = {sandbox['project'] / 'pw.txt', argv_log, sandbox['root'] / 'pi-driver.mjs'}
    assert SSHPASS_PASSWORD not in _hook_files_text(sandbox, ours).replace(command, '')
    assert_private(gateway)


# --- A short server name, completed by this machine's search suffixes (macOS's scutil) --------------------------

SHORT_COMMAND = 'scp -F backup.conf customers.sql build-box:/srv'
# lab.acme.com comes first but leads elsewhere, so build-box went to corp.acme.com.
SHORT_NAMES = {'build-box': ['10.0.4.12'], 'build-box.lab.acme.com': ['10.99.0.1'],
               'build-box.corp.acme.com': ['10.0.4.12']}
SCUTIL_OUT = ('DNS configuration\n\nresolver #1\n  search domain[0] : lab.acme.com\n'
              '  search domain[1] : corp.acme.com\n  nameserver[0] : 10.0.0.2\n')
# Python's and Node's resolvers answering from UNBOUND_TEST_DNS (addresses or "hang"); the hook is the shipped file.
PY_DNS = '''import json, os, socket, time
_table, _real = json.loads(os.environ.get('UNBOUND_TEST_DNS') or '{}'), socket.getaddrinfo
def _lookup(host, *args, **kwargs):
    found = _table.get(host[:-1] if host.endswith('.') else host)
    if found == 'hang':
        time.sleep(30)
    if found:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 0)) for ip in found]
    return _real(host, *args, **kwargs)
socket.getaddrinfo = _lookup
'''
NODE_DNS = '''import { createRequire, syncBuiltinESMExports } from "node:module";
const dns = createRequire(import.meta.url)("node:dns/promises");
const table = JSON.parse(process.env.UNBOUND_TEST_DNS || "{}");
const real = dns.lookup;
dns.lookup = async (host, options) => {
  const found = table[host.endsWith(".") ? host.slice(0, -1) : host];
  if (found === "hang") return new Promise(() => {});
  if (!found) return real(host, options);
  const all = found.map((address) => ({ address, family: 4 }));
  return options && options.all ? all : all[0];
};
syncBuiltinESMExports();
'''


def short_name_env(sandbox, gateway, names, scutil_sleep=0):
    stub = sandbox['root'] / 'dns-stub'
    stub.mkdir(exist_ok=True)
    (stub / 'sitecustomize.py').write_text(PY_DNS)
    (stub / 'dns.mjs').write_text(NODE_DNS)
    scutil = sandbox['bin'] / 'scutil'
    script = "#!/bin/sh\n[ %d = 0 ] || exec sleep %d\nprintf '%%s' '%s'\n"
    scutil.write_text(script % (scutil_sleep, scutil_sleep, SCUTIL_OUT))
    scutil.chmod(0o755)
    return {**hook_env(sandbox, gateway), 'PYTHONPATH': str(stub), 'UNBOUND_TEST_DNS': json.dumps(names),
            'NODE_OPTIONS': '--import=' + (stub / 'dns.mjs').as_uri()}


def short_name_endpoints(gateway, tool):
    calls = [entry for entry in tool_entries(turn_log(gateway, tool)) if command_of(entry) == SHORT_COMMAND]
    assert len(calls) == 1, json.dumps(calls, indent=2)
    return (calls[0].get('transfer') or {}).get('endpoints')


@pytest.mark.skipif(sys.platform != 'darwin', reason='reads the search suffixes from scutil, which is macOS')
@pytest.mark.parametrize('tool', sorted(RUNS))
def test_a_short_name_is_sent_under_the_full_name_this_machine_completed_it_with(tool, sandbox, gateway):
    RUNS[tool](sandbox, short_name_env(sandbox, gateway, SHORT_NAMES), command=SHORT_COMMAND)
    assert short_name_endpoints(gateway, tool) == [
        {'direction': 'out', 'host': 'build-box', 'resolved_host': 'build-box.corp.acme.com', 'address': 'private'}]
    assert_private(gateway)


@pytest.mark.skipif(sys.platform != 'darwin', reason='reads the search suffixes from scutil, which is macOS')
@pytest.mark.parametrize('stall', ['dns', 'scutil'])
@pytest.mark.parametrize('tool', sorted(RUNS))
def test_a_hanging_suffix_lookup_keeps_the_name_and_never_holds_the_agent(tool, stall, sandbox, gateway):
    started = time.monotonic()
    RUNS[tool](sandbox, short_name_env(sandbox, gateway, SHORT_NAMES), command=SHORT_COMMAND)
    baseline = time.monotonic() - started
    gateway.requests.clear()
    names = {**SHORT_NAMES, 'build-box.lab.acme.com': 'hang', 'build-box.corp.acme.com': 'hang'} \
        if stall == 'dns' else SHORT_NAMES
    started = time.monotonic()
    RUNS[tool](sandbox, short_name_env(sandbox, gateway, names, scutil_sleep=30 if stall == 'scutil' else 0),
               command=SHORT_COMMAND)
    # The suffix lookups share one DNS timeout of 1.5 s; the rest is slack for a loaded machine.
    assert time.monotonic() - started < baseline + 4.0
    endpoints = short_name_endpoints(gateway, tool)
    assert [(e['host'], e['resolved_host']) for e in endpoints] == [('build-box', 'build-box')], endpoints


# --- The shell each hook names for the command, on the policy check and the turn log -----------------------------


def _login_shell():
    import pwd
    name = os.path.basename(pwd.getpwuid(os.getuid()).pw_shell or '').lower()
    return name if name in ('bash', 'zsh', 'sh', 'fish', 'dash', 'ksh') else 'zsh'


def _codex_shell():
    """Codex runs a login shell it supports, else zsh on macOS and bash elsewhere."""
    import pwd
    name = os.path.basename(pwd.getpwuid(os.getuid()).pw_shell or '').lower()
    return name if name in ('bash', 'zsh', 'sh') else 'zsh' if sys.platform == 'darwin' else 'bash'


# On macOS and Linux, with SHELL=/bin/zsh: (shell, how the hook knows) for each agent's shell tool.
EXPECTED_SHELL = {
    'claude-code': ('zsh', 'tool'),          # Claude Code's Bash tool runs the user's bash or zsh.
    'cursor': ('zsh', 'agent_rule'),         # Cursor runs $SHELL.
    'copilot': ('bash', 'tool'),             # Copilot CLI's lowercase `bash` tool.
    'codex': (None, 'agent_rule'),           # Codex runs the account's login shell if it supports it; below.
    'augment': ('zsh', 'agent_rule'),        # Auggie runs $SHELL when it is bash, zsh, fish or sh.
    'pi': ('bash', 'tool'),                  # Pi's bash tool runs bash.
}


def shell_env(sandbox, gateway):
    return {**hook_env(sandbox, gateway), 'SHELL': '/bin/zsh'}


def shell_of(entry):
    return entry.get('shell'), entry.get('shell_source')


@pytest.mark.parametrize('tool', sorted(RUNS))
def test_the_real_hook_names_the_shell_on_the_policy_check_and_not_again_in_the_turn_log(tool, sandbox, gateway):
    expected = EXPECTED_SHELL[tool]
    if tool == 'codex':
        expected = (_codex_shell(), 'agent_rule')
    RUNS[tool](sandbox, shell_env(sandbox, gateway))

    calls = [entry for entry in tool_entries(turn_log(gateway, tool)) if command_of(entry) == COMMAND]
    assert len(calls) == 1, json.dumps(calls, indent=2)
    # The policy check carries the shell; the turn log's copy was never read, so it is not sent.
    assert shell_of(calls[0]) == (None, None), json.dumps(calls[0], indent=2)
    checks = [r['body'] for r in gateway.requests if 'pretool' in r['path'] and isinstance(r['body'], dict)
              and (r['body'].get('pre_tool_use_data') or {}).get('command') == COMMAND]
    assert checks, 'no policy check for the command: %s' % sorted({r['path'] for r in gateway.requests})
    for body in checks:
        assert shell_of(body['pre_tool_use_data']) == expected, json.dumps(body['pre_tool_use_data'], indent=2)


@pytest.mark.parametrize('tool', sorted(RUNS))
def test_the_real_hook_names_this_machines_os_on_the_policy_check(tool, sandbox, gateway):
    expected = {'darwin': 'macos', 'linux': 'linux', 'win32': 'windows'}[sys.platform]
    RUNS[tool](sandbox, shell_env(sandbox, gateway))

    checks = [r['body'] for r in gateway.requests if 'pretool' in r['path'] and isinstance(r['body'], dict)
              and (r['body'].get('pre_tool_use_data') or {}).get('command') == COMMAND]
    assert checks, 'no policy check for the command: %s' % sorted({r['path'] for r in gateway.requests})
    for body in checks:
        assert body['pre_tool_use_data'].get('os') == expected, json.dumps(body['pre_tool_use_data'], indent=2)


def test_cursor_names_this_machines_os_on_a_native_file_check(sandbox, gateway):
    expected = {'darwin': 'macos', 'linux': 'linux', 'win32': 'windows'}[sys.platform]
    project = str(sandbox['project'])
    event = {'conversation_id': str(uuid.uuid4()), 'generation_id': str(uuid.uuid4()),
             'model': 'claude-4.5-sonnet', 'cursor_version': '2.0.77', 'workspace_roots': [project],
             'user_email': 'dev@example.com', 'transcript_path': None, 'hook_event_name': 'preToolUse',
             'tool_name': 'Write', 'tool_input': {'file_path': '/ETC/sudoers', 'content': 'x'},
             'tool_use_id': 'call_write'}
    fire('cursor', event, shell_env(sandbox, gateway), project)

    checks = [r['body'] for r in gateway.requests if 'pretool' in r['path'] and isinstance(r['body'], dict)
              and (r['body'].get('pre_tool_use_data') or {}).get('tool_name') == 'Write']
    assert checks, 'no policy check for the Write: %s' % sorted({r['path'] for r in gateway.requests})
    for body in checks:
        assert body['pre_tool_use_data'].get('os') == expected, json.dumps(body['pre_tool_use_data'], indent=2)


def _vscode_user_settings(home):
    if sys.platform == 'darwin':
        return home / 'Library' / 'Application Support' / 'Code' / 'User' / 'settings.json'
    return home / '.config' / 'Code' / 'User' / 'settings.json'


def test_copilot_in_vs_code_names_the_terminal_profile_copilot_runs_in(sandbox, gateway):
    # VS Code writes settings with comments and trailing commas; Copilot's own terminal profile wins over the default.
    key = 'osx' if sys.platform == 'darwin' else 'linux'
    settings = _vscode_user_settings(sandbox['home'])
    settings.parent.mkdir(parents=True)
    settings.write_text('{\n  // the agent\'s terminal\n  "chat.tools.terminal.terminalProfile.%s": {"path": "/bin/bash"},\n'
                        '  "terminal.integrated.defaultProfile.%s": "zsh",\n}\n' % (key, key))
    env, project = shell_env(sandbox, gateway), str(sandbox['project'])
    event = {'session_id': str(uuid.uuid4()), 'cwd': project, 'hook_event_name': 'PreToolUse',
             'tool_name': 'run_in_terminal', 'tool_input': {'command': COMMAND, 'explanation': 'copy', 'goal': 'copy'}}
    fire('copilot', event, env, project)

    checks = [r['body']['pre_tool_use_data'] for r in gateway.requests if 'pretool' in r['path']]
    assert checks and all(shell_of(c) == ('bash', 'agent_rule') for c in checks), json.dumps(checks, indent=2)


def test_augment_names_the_shell_its_settings_pick(sandbox, gateway):
    (sandbox['home'] / '.augment').mkdir()
    (sandbox['home'] / '.augment' / 'settings.json').write_text(json.dumps({'shellPath': '/usr/local/bin/fish'}))
    run_augment(sandbox, shell_env(sandbox, gateway))

    checks = [r['body']['pre_tool_use_data'] for r in gateway.requests if 'pretool' in r['path'] and isinstance(r['body'], dict)
              and (r['body'].get('pre_tool_use_data') or {}).get('command') == COMMAND]
    assert checks and all(shell_of(c) == ('fish', 'agent_rule') for c in checks), json.dumps(checks, indent=2)


def test_cursor_names_no_shell_when_shell_is_one_the_hook_does_not_know(sandbox, gateway):
    # Cursor runs $SHELL, so an unknown one is sent as nothing; the call is still checked and logged.
    run_cursor(sandbox, {**hook_env(sandbox, gateway), 'SHELL': '/opt/bin/nu'})

    calls = [entry for entry in tool_entries(turn_log(gateway, 'cursor')) if command_of(entry) == COMMAND]
    assert [shell_of(c) for c in calls] == [(None, None)], json.dumps(calls, indent=2)
    checks = [r['body']['pre_tool_use_data'] for r in gateway.requests if 'pretool' in r['path']
              and (r['body'].get('pre_tool_use_data') or {}).get('command') == COMMAND]
    assert checks and all(shell_of(c) == (None, None) for c in checks), json.dumps(checks, indent=2)


def test_codex_logs_a_call_whose_shell_the_model_picked_without_a_shell(sandbox, gateway):
    run_codex(sandbox, shell_env(sandbox, gateway), extra_arguments={'shell': '/bin/bash'})

    calls = [entry for entry in tool_entries(turn_log(gateway, 'codex')) if command_of(entry) == COMMAND]
    assert [shell_of(c) for c in calls] == [(None, None)], json.dumps(calls, indent=2)
