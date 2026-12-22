"""Every shipped hook, run as its editor runs it against a recording server, sends the accounts each shell call acted
as on the turn log, and nothing else changes.

Each test runs the hook file as a subprocess, with a sandboxed $HOME holding fake AWS, kubeconfig, Azure, gh and git
configuration, the real `git`, `gh` and `kubectl`, and every proxy pointed at a closed port. The comparisons against
the hook as it was before account resolution load that version from the last staging commit without it.

Set UNBOUND_ACCOUNT_E2E_OUT to a folder to keep each turn-log body there as <test>_<tool>.json, and
UNBOUND_ACCOUNT_E2E_STAGING to an extracted tree of that commit where this checkout has no git history.
"""

import base64
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.conftest import REPO
from tests.test_transfer_e2e import (  # noqa: F401  (gateway and sandbox are fixtures)
    HOOKS, TURN_LOG_PATHS, command_of, gateway, hook_env, sandbox, tool_entries, turn_log, write_jsonl,
)

TOOLS = sorted(HOOKS)
# The keys account resolution adds to a shell call's turn-log entry; nothing else may differ from the old hook.
NEW_KEYS = frozenset({'accounts', 'pushed_repo', 'pushed_remote', 'pushed', 'gh_repo'})
# What the older hook still sends on each tool call and this one no longer does: the shell rides on the policy check only.
DROPPED_KEYS = frozenset({'shell', 'shell_source'})
# The remote's host, sent beside the project and branch on the turn and each call, and beside a push's repository.
HOST_KEYS = frozenset({'git_host', 'pushed_host'})
# The hook's own per-turn lookup budget (_ACCOUNT_TURN_BUDGET).
TURN_BUDGET = 10.0

# Credentials planted in every file a CLI keeps them in; none may ever reach the gateway.
GH_TOKEN = 'gho_E2ESECRETghTOKEN0123456789abcdef'  # gitleaks:allow
AWS_SECRET = 'E2ESECRETawsSecretKey/0123456789abcdefXYZ'  # gitleaks:allow
AWS_KEY_ID = 'AKIAE2ESECRET0000001'  # gitleaks:allow
KUBE_TOKEN = 'E2ESECRETkubeBearerToken.0123456789'  # gitleaks:allow
KUBE_KEY_RAW = 'E2ESECRETkubeClientKeyData'  # gitleaks:allow
# kubeconfig keeps key data base64-encoded, and kubectl refuses the file otherwise.
KUBE_KEY = base64.b64encode(KUBE_KEY_RAW.encode()).decode()
AZURE_TOKEN = 'E2ESECRETazureRefreshToken0123456789'  # gitleaks:allow
DOCKER_AUTH = 'E2ESECRETdockerAuth0123456789'  # gitleaks:allow
GIT_CREDENTIAL = 'E2ESECRETgitPassword0123456789'  # gitleaks:allow
SECRETS = (GH_TOKEN, AWS_SECRET, AWS_KEY_ID, KUBE_TOKEN, KUBE_KEY, KUBE_KEY_RAW, AZURE_TOKEN, DOCKER_AUTH, GIT_CREDENTIAL)

EMAIL = 'dev@acme.test'
GH_LOGIN = 'acme-dev'
PROD_ACCOUNT = '111122223333'
DEFAULT_ROLE_ACCOUNT = '444455556666'
ECR_ACCOUNT = '123456789012'
PROD_SERVER = 'https://prod.k8s.acme.test:6443'
DEV_SERVER = 'https://dev.k8s.acme.test:6443'
SUB_PROD = '11111111-1111-4111-8111-111111111111'
SUB_DEV = '22222222-2222-4222-8222-222222222222'
TENANT = '99999999-9999-4999-8999-999999999999'
ECR_IMAGE = '%s.dkr.ecr.us-east-1.amazonaws.com/app:1' % ECR_ACCOUNT

GH_ACCOUNT = {'platform': 'github', 'host': 'github.com', 'login': GH_LOGIN, 'source': 'command'}
AWS_PROD = {'platform': 'aws', 'account_id': PROD_ACCOUNT, 'profile': 'prod', 'source': 'file'}
AWS_DEFAULT = {'platform': 'aws', 'account_id': DEFAULT_ROLE_ACCOUNT, 'profile': 'default', 'source': 'file'}
KUBE_PROD = {'platform': 'kubernetes', 'server': PROD_SERVER, 'cluster': 'prod-cluster', 'context': 'prod',
             'source': 'command'}
KUBE_CURRENT = {'platform': 'kubernetes', 'server': PROD_SERVER, 'cluster': 'prod-cluster', 'source': 'command'}
AZURE_PROD = {'platform': 'azure', 'subscription_id': SUB_PROD, 'subscription_name': 'Acme Prod', 'tenant_id': TENANT,
              'tenant_domain': 'acme.onmicrosoft.com', 'source': 'file'}
DOCKER_ECR = [{'platform': 'docker', 'registry': ECR_IMAGE.split('/')[0], 'source': 'hostname'},
              {'platform': 'aws', 'account_id': ECR_ACCOUNT, 'source': 'hostname'}]

AWS_CONFIG = """\
[default]
role_arn = arn:aws:iam::%s:role/deploy
source_profile = base

[profile base]
region = us-east-1

[profile prod]
sso_start_url = https://acme.awsapps.com/start
sso_region = us-east-1
sso_account_id = %s
sso_role_name = Admin
""" % (DEFAULT_ROLE_ACCOUNT, PROD_ACCOUNT)
AWS_CREDENTIALS = '[base]\naws_access_key_id = %s\naws_secret_access_key = %s\n' % (AWS_KEY_ID, AWS_SECRET)
KUBECONFIG = """\
apiVersion: v1
kind: Config
current-context: prod
clusters:
- name: prod-cluster
  cluster:
    server: %s
- name: dev-cluster
  cluster:
    server: %s
contexts:
- name: prod
  context: {cluster: prod-cluster, user: prod-admin}
- name: dev
  context: {cluster: dev-cluster, user: dev-admin}
users:
- name: prod-admin
  user: {token: %s}
- name: dev-admin
  user: {client-key-data: %s}
""" % (PROD_SERVER, DEV_SERVER, KUBE_TOKEN, KUBE_KEY)
GH_HOSTS = 'github.com:\n    user: %s\n    oauth_token: %s\n    git_protocol: https\n' % (GH_LOGIN, GH_TOKEN)
AZURE_PROFILE = {'installationId': 'e2e', 'subscriptions': [
    {'id': SUB_PROD, 'name': 'Acme Prod', 'state': 'Enabled', 'tenantId': TENANT,
     'tenantDefaultDomain': 'acme.onmicrosoft.com', 'isDefault': True, 'environmentName': 'AzureCloud',
     'user': {'name': EMAIL, 'type': 'user'}},
    {'id': SUB_DEV, 'name': 'Acme Dev', 'state': 'Enabled', 'tenantId': TENANT, 'isDefault': False,
     'environmentName': 'AzureCloud', 'user': {'name': EMAIL, 'type': 'user'}}]}

# One command per platform, each with the accounts the hook must send for it.
PLATFORM_CALLS = [
    # A commit names no account: the committer email is never sent.
    ('git commit -m "ship it"', None),
    ('gh pr create --title ship --body done', [GH_ACCOUNT]),
    ('aws --profile prod s3 ls', [AWS_PROD]),
    ('kubectl --context prod get pods', [KUBE_PROD]),
    ('az vm list --subscription "Acme Prod"', [AZURE_PROD]),
    ('docker push %s' % ECR_IMAGE, DOCKER_ECR),
]

STAGING_HOOKS = {}

WINDOWS = os.name == 'nt'
# What Python and the CLIs need to start on Windows, passed through from the runner's own environment.
_WINDOWS_PASSTHROUGH = ('SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'PROCESSOR_ARCHITECTURE',
                        'NUMBER_OF_PROCESSORS', 'USERNAME', 'USERDOMAIN')

pytestmark = pytest.mark.skipif(not all(shutil.which(name) for name in ('git', 'gh', 'kubectl')),
                                reason='needs the real git, gh and kubectl')


# --- Sandbox -----------------------------------------------------------------------------------------------------


def _home_env(home):
    """The variables every CLI reads its home from: HOME, and on Windows the profile and AppData folders too."""
    env = {'HOME': str(home)}
    if WINDOWS:
        drive, rest = os.path.splitdrive(str(home))
        env.update({'USERPROFILE': str(home), 'HOMEDRIVE': drive, 'HOMEPATH': rest,
                    'APPDATA': str(home / 'AppData' / 'Roaming'), 'LOCALAPPDATA': str(home / 'AppData' / 'Local')})
        env.update({name: os.environ[name] for name in _WINDOWS_PASSTHROUGH if name in os.environ})
    return env


def _system_path():
    """The system folders, with git; on Windows git's own folder, since it is not in System32."""
    if WINDOWS:
        root = os.environ.get('SYSTEMROOT', r'C:\Windows')
        return os.pathsep.join([os.path.dirname(shutil.which('git')), os.path.join(root, 'System32'), root])
    return '/usr/bin:/bin:/usr/sbin:/sbin'


def _git(project, home, *args):
    subprocess.run(['git', *args], cwd=str(project), check=True, capture_output=True,
                   env={**_home_env(home), 'PATH': _system_path(), 'GIT_CONFIG_NOSYSTEM': '1'})


def _gh_hosts(home):
    """Where gh keeps its logins: AppData on Windows, ~/.config elsewhere."""
    if WINDOWS:
        return home / 'AppData' / 'Roaming' / 'GitHub CLI' / 'hosts.yml'
    return home / '.config' / 'gh' / 'hosts.yml'


def _add_tools(bin_dir):
    """The real gh and kubectl, which the hook runs for its two lookups; copied where a link cannot be made."""
    for name in ('gh', 'kubectl'):
        found = shutil.which(name)
        target = bin_dir / os.path.basename(found)
        if WINDOWS:
            shutil.copy2(found, str(target))
        else:
            os.symlink(found, str(target))


def _write_accounts(home):
    (home / '.gitconfig').write_text('[user]\n\temail = %s\n\tname = Dev\n' % EMAIL)
    (home / '.git-credentials').write_text('https://%s:%s@github.com\n' % (GH_LOGIN, GIT_CREDENTIAL))
    (home / '.aws').mkdir()
    (home / '.aws' / 'config').write_text(AWS_CONFIG)
    (home / '.aws' / 'credentials').write_text(AWS_CREDENTIALS)
    (home / '.kube').mkdir()
    (home / '.kube' / 'config').write_text(KUBECONFIG)
    _gh_hosts(home).parent.mkdir(parents=True)
    _gh_hosts(home).write_text(GH_HOSTS)
    (home / '.azure').mkdir()
    # The Azure CLI writes its profile with a UTF-8 BOM.
    (home / '.azure' / 'azureProfile.json').write_bytes(b'\xef\xbb\xbf' + json.dumps(AZURE_PROFILE).encode())
    (home / '.azure' / 'msal_token_cache.json').write_text(json.dumps({'RefreshToken': {'x': {'secret': AZURE_TOKEN}}}))
    (home / '.docker').mkdir()
    (home / '.docker' / 'config.json').write_text(json.dumps({'auths': {ECR_IMAGE.split('/')[0]: {'auth': DOCKER_AUTH}}}))


@pytest.fixture(scope='session')
def warm_tools():
    """Runs gh and kubectl once before any turn, so a turn's lookup budget never pays the runner's cold start.

    A fresh CI runner takes 2 to 3 s to start the 80 MB kubectl the first time, which alone spends Augment's and
    Cursor's 3 s lookup budget, so the hook rightly sends no account and the test fails for the runner's sake."""
    for argv in (['gh', '--version'], ['kubectl', 'version', '--client']):
        try:
            subprocess.run(argv, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass  # A tool that will not start fails the tests that use it, with the hook's own output.


@pytest.fixture
def accounts(sandbox, warm_tools):
    """The transfer sandbox, with every platform's configuration and a checkout that has two GitHub remotes."""
    home, project = sandbox['home'], sandbox['project']
    _write_accounts(home)
    _git(project, home, 'init', '-q', '-b', 'main')
    _git(project, home, 'remote', 'add', 'origin', 'https://github.com/acme/app.git')
    _git(project, home, 'remote', 'add', 'backup', 'https://github.com/acme-backup/app.git')
    _add_tools(sandbox['bin'])
    return sandbox


def env_for(sandbox, gateway):
    if not WINDOWS:
        return {**hook_env(sandbox, gateway), 'SHELL': '/bin/zsh'}
    tmp = str(sandbox['tmp'])
    return {**hook_env(sandbox, gateway), **_home_env(sandbox['home']), 'TEMP': tmp, 'TMP': tmp,
            'PATH': os.pathsep.join([str(sandbox['bin']), _system_path()])}


# The last staging commit before account resolution; origin/staging resolves accounts once this has merged.
BEFORE_ACCOUNTS = 'b5fefecc46d744a50ce5df41eebacf69bcc15e99'

def staging_hook(tool, tmp_root):
    """The hook file as it was before account resolution, written outside the repository."""
    relative = HOOKS[tool].relative_to(REPO)
    if tool not in STAGING_HOOKS:
        staging_tree = os.environ.get('UNBOUND_ACCOUNT_E2E_STAGING')
        try:
            text = (Path(staging_tree) / relative).read_text(encoding='utf-8') if staging_tree else subprocess.run(['git', 'show', '%s:%s' % (BEFORE_ACCOUNTS, relative.as_posix())], cwd=str(REPO),
                                  check=True, capture_output=True, text=True).stdout
        except (OSError, subprocess.CalledProcessError):
            pytest.skip('the commit before account resolution is not available to compare against')
        assert 'KEEP IN SYNC: account resolution' not in text, 'the comparison commit already resolves accounts'
        STAGING_HOOKS[tool] = text
    path = tmp_root / 'staging-hooks' / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(STAGING_HOOKS[tool], encoding='utf-8')
    return path


# --- One turn of several shell calls, through the events each agent fires ----------------------------------------


class Turn:
    """Fires each event of one turn at a hook file and keeps how long the hook took."""

    def __init__(self, hook, env, cwd):
        self.hook, self.env, self.cwd, self.seconds, self.last = hook, env, str(cwd), 0.0, 0.0

    def fire(self, event):
        started = time.monotonic()
        result = subprocess.run([sys.executable, str(self.hook)], input=json.dumps(event), capture_output=True,
                                text=True, timeout=120, env=self.env, cwd=self.cwd)
        self.last = time.monotonic() - started
        self.seconds += self.last
        assert result.returncode == 0, '%s %s exited %d: %s' % (
            self.hook, event.get('hook_event_name'), result.returncode, result.stderr[-600:])
        if result.stdout.strip():
            answer = json.loads(result.stdout)
            assert answer.get('decision') not in ('block', 'deny'), answer
            assert answer.get('permission') != 'deny', answer
        return result


def _stamp(t0, offset):
    return (t0 + timedelta(seconds=offset)).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'


PROMPT = 'ship the release'
REPLY = 'Shipped.'


class FileEdit:
    """A turn step that edits a file through the agent's own file tool, as the agent would."""

    def __init__(self, path, old, new):
        self.path, self.old, self.new = str(path), old, new

    def apply(self):
        text = Path(self.path).read_text()
        assert self.old in text, '%r not in %s' % (self.old, self.path)
        Path(self.path).write_text(text.replace(self.old, self.new))

    def patch(self):
        return '*** Begin Patch\n*** Update File: %s\n@@\n-%s\n+%s\n*** End Patch' % (self.path, self.old, self.new)


def turn_claude(turn, sandbox, commands, session, t0, pre):
    project = str(sandbox['project'])
    transcript = sandbox['home'] / '.claude' / 'projects' / 'project' / ('%s.jsonl' % session)
    base = {'session_id': session, 'transcript_path': str(transcript), 'cwd': project, 'permission_mode': 'default'}
    turn.fire({**base, 'hook_event_name': 'UserPromptSubmit', 'prompt': PROMPT})
    lines = [{'type': 'user', 'sessionId': session, 'cwd': project, 'timestamp': _stamp(t0, 1), 'uuid': 'u0',
              'message': {'role': 'user', 'content': PROMPT}}]
    for i, command in enumerate(commands):
        tool_id, tool_input = 'toolu_e2e_%02d' % i, {'command': command, 'description': 'step %d' % i}
        call = {**base, 'tool_name': 'Bash', 'tool_input': tool_input, 'tool_use_id': tool_id}
        if isinstance(command, FileEdit):
            command.apply()
            tool_input = {'file_path': command.path, 'old_string': command.old, 'new_string': command.new}
            call = {**base, 'tool_name': 'Edit', 'tool_input': tool_input, 'tool_use_id': tool_id}
        if pre:
            turn.fire({**call, 'hook_event_name': 'PreToolUse'})
        turn.fire({**call, 'hook_event_name': 'PostToolUse', 'tool_response': {
            'stdout': '', 'stderr': '', 'interrupted': False, 'isImage': False}})
        name = call['tool_name']
        lines += [
            {'type': 'assistant', 'sessionId': session, 'cwd': project, 'timestamp': _stamp(t0, 2 + 2 * i),
             'uuid': 'a%d' % i, 'message': {'id': 'msg_%d' % i, 'role': 'assistant', 'model': 'claude-sonnet-4-5',
                                             'content': [{'type': 'tool_use', 'id': tool_id, 'name': name,
                                                          'input': tool_input}],
                                             'usage': {'input_tokens': 10, 'output_tokens': 5}}},
            {'type': 'user', 'sessionId': session, 'cwd': project, 'timestamp': _stamp(t0, 3 + 2 * i),
             'uuid': 'r%d' % i, 'message': {'role': 'user', 'content': [
                 {'type': 'tool_result', 'tool_use_id': tool_id, 'content': '', 'is_error': False}]}}]
    lines.append({'type': 'assistant', 'sessionId': session, 'cwd': project,
                  'timestamp': _stamp(t0, 4 + 2 * len(commands)), 'uuid': 'end',
                  'message': {'id': 'msg_end', 'role': 'assistant', 'model': 'claude-sonnet-4-5',
                              'content': [{'type': 'text', 'text': REPLY}],
                              'usage': {'input_tokens': 12, 'output_tokens': 7}}})
    write_jsonl(transcript, lines)
    turn.fire({**base, 'hook_event_name': 'Stop', 'stop_hook_active': False, 'last_assistant_message': REPLY})


def turn_cursor(turn, sandbox, commands, session, t0, pre):
    project = str(sandbox['project'])
    base = {'conversation_id': session, 'generation_id': session[::-1], 'model': 'claude-4.5-sonnet',
            'cursor_version': '2.0.77', 'workspace_roots': [project], 'user_email': EMAIL, 'transcript_path': None}
    turn.fire({**base, 'hook_event_name': 'beforeSubmitPrompt', 'prompt': PROMPT, 'attachments': []})
    for i, command in enumerate(commands):
        if isinstance(command, FileEdit):
            command.apply()
            turn.fire({**base, 'hook_event_name': 'afterFileEdit', 'file_path': command.path,
                       'edits': [{'old_string': command.old, 'new_string': command.new}]})
            continue
        shell = {'tool_name': 'Shell', 'tool_input': {'command': command, 'cwd': project},
                 'tool_use_id': 'call_e2e_%02d' % i}
        if pre:
            turn.fire({**base, **shell, 'hook_event_name': 'preToolUse'})
            turn.fire({**base, 'hook_event_name': 'beforeShellExecution', 'command': command, 'cwd': project})
        turn.fire({**base, 'hook_event_name': 'afterShellExecution', 'command': command, 'cwd': project,
                   'output': '', 'duration': 412})
        turn.fire({**base, **shell, 'hook_event_name': 'postToolUse', 'tool_output': '', 'duration': 412})
    turn.fire({**base, 'hook_event_name': 'afterAgentResponse', 'text': REPLY})
    turn.fire({**base, 'hook_event_name': 'stop', 'status': 'completed', 'loop_count': 0})


def turn_copilot(turn, sandbox, commands, session, t0, pre):
    project = str(sandbox['project'])
    events = sandbox['home'] / '.copilot' / 'session-state' / session / 'events.jsonl'
    base = {'session_id': session, 'cwd': project, 'transcript_path': str(events)}
    write_jsonl(events, [
        {'type': 'session.start', 'id': 'e0', 'timestamp': _stamp(t0, 0), 'data': {'sessionId': session}},
        {'type': 'user.message', 'id': 'e1', 'timestamp': _stamp(t0, 0), 'data': {'content': PROMPT}},
    ])
    turn.fire({**base, 'hook_event_name': 'UserPromptSubmit', 'prompt': PROMPT, 'timestamp': _stamp(t0, 0)})
    lines = []
    for i, command in enumerate(commands):
        arguments = {'command': command, 'description': 'step %d' % i}
        call = {'tool_name': 'bash', 'tool_input': arguments}
        if isinstance(command, FileEdit):
            command.apply()
            arguments = {'path': command.path, 'old_str': command.old, 'new_str': command.new}
            call = {'tool_name': 'str_replace', 'tool_input': arguments}
        if pre:
            turn.fire({**base, **call, 'hook_event_name': 'PreToolUse'})
        turn.fire({**base, **call, 'hook_event_name': 'PostToolUse', 'tool_response': {'output': ''}})
        call_id = 'call_e2e_%02d' % i
        lines += [
            {'type': 'assistant.message', 'id': 'm%d' % i, 'timestamp': _stamp(t0, 1 + i), 'data': {
                'content': '', 'model': 'claude-sonnet-4.5',
                'toolRequests': [{'toolCallId': call_id, 'name': call['tool_name'], 'arguments': arguments}]}},
            {'type': 'tool.execution_start', 'id': 's%d' % i, 'timestamp': _stamp(t0, 1 + i),
             'data': {'toolCallId': call_id, 'toolName': call['tool_name'], 'arguments': arguments}},
            {'type': 'tool.execution_complete', 'id': 'c%d' % i, 'timestamp': _stamp(t0, 1.5 + i),
             'data': {'toolCallId': call_id, 'success': True,
                      # What Copilot 1.0.60 and later end a finished shell call with.
                      'result': {'content': '<shellId: 0 completed with exit code 0>'}}}]
    lines.append({'type': 'assistant.message', 'id': 'end', 'timestamp': _stamp(t0, 2 + len(commands)),
                  'data': {'content': REPLY, 'model': 'claude-sonnet-4.5'}})
    with open(events, 'a') as handle:
        for line in lines:
            handle.write(json.dumps(line) + '\n')
    turn.fire({**base, 'hook_event_name': 'Stop', 'stop_hook_active': False})


def turn_codex(turn, sandbox, commands, session, t0, pre):
    project = str(sandbox['project'])
    rollout = sandbox['home'] / '.codex' / 'sessions' / '2026' / '10' / '28' / ('rollout-%s.jsonl' % session)
    base = {'session_id': session, 'transcript_path': str(rollout), 'cwd': project, 'model': 'gpt-5-codex',
            'permission_mode': 'default'}
    write_jsonl(rollout, [{'timestamp': _stamp(t0, -5), 'type': 'session_meta',
                           'payload': {'id': session, 'cwd': project, 'originator': 'codex_cli_rs'}}])
    turn.fire({**base, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 'turn-1', 'prompt': PROMPT})
    output = 'Chunk ID: 1a2b3c\nWall time: 0.4 seconds\nProcess exited with code 0\nOriginal token count: 0\nOutput:\n'
    lines = [{'timestamp': _stamp(t0, 1), 'type': 'response_item', 'payload': {
        'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': PROMPT}]}}]
    for i, command in enumerate(commands):
        if isinstance(command, FileEdit):
            command.apply()
            lines += [
                {'timestamp': _stamp(t0, 2 + i), 'type': 'response_item', 'payload': {
                    'type': 'custom_tool_call', 'status': 'completed', 'name': 'apply_patch',
                    'call_id': 'call_e2e_%02d' % i, 'input': command.patch()}},
                {'timestamp': _stamp(t0, 2.5 + i), 'type': 'response_item', 'payload': {
                    'type': 'custom_tool_call_output', 'call_id': 'call_e2e_%02d' % i,
                    'output': json.dumps({'output': 'Success. Updated the following files:\nM %s' % command.path})}}]
            continue
        call = {'tool_name': 'Bash', 'tool_input': {'command': command}, 'tool_use_id': 'call_e2e_%02d' % i,
                'turn_id': 'turn-1'}
        if pre:
            turn.fire({**base, **call, 'hook_event_name': 'PreToolUse'})
        turn.fire({**base, **call, 'hook_event_name': 'PostToolUse', 'tool_response': output})
        lines += [
            {'timestamp': _stamp(t0, 2 + i), 'type': 'response_item', 'payload': {
                'type': 'function_call', 'name': 'exec_command', 'call_id': 'call_e2e_%02d' % i,
                'arguments': json.dumps({'cmd': command, 'workdir': project})}},
            {'timestamp': _stamp(t0, 2.5 + i), 'type': 'response_item', 'payload': {
                'type': 'function_call_output', 'call_id': 'call_e2e_%02d' % i, 'output': output}}]
    end = 3 + len(commands)
    lines += [
        {'timestamp': _stamp(t0, end), 'type': 'response_item', 'payload': {
            'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': REPLY}]}},
        {'timestamp': _stamp(t0, end), 'type': 'event_msg', 'payload': {
            'type': 'token_count', 'info': {'last_token_usage': {
                'input_tokens': 10, 'cached_input_tokens': 0, 'output_tokens': 5, 'total_tokens': 15}}}}]
    with open(rollout, 'a') as handle:
        for line in lines:
            handle.write(json.dumps(line) + '\n')
    turn.fire({**base, 'hook_event_name': 'Stop', 'turn_id': 'turn-1', 'stop_hook_active': False,
               'last_assistant_message': REPLY})


def turn_augment(turn, sandbox, commands, session, t0, pre):
    project = str(sandbox['project'])
    base = {'conversation_id': session, 'workspace_roots': [project], 'context': {'userEmail': EMAIL}}
    for i, command in enumerate(commands):
        call = {'tool_name': 'launch-process', 'tool_use_id': 'toolu_aug_e2e_%02d' % i,
                'tool_input': {'command': command, 'wait': True, 'max_wait_seconds': 60, 'cwd': project}}
        if isinstance(command, FileEdit):
            command.apply()
            call = {'tool_name': 'str-replace-editor', 'tool_use_id': 'toolu_aug_e2e_%02d' % i,
                    'tool_input': {'command': 'str_replace', 'path': command.path,
                                   'old_str_1': command.old, 'new_str_1': command.new}}
        if pre:
            turn.fire({**base, **call, 'hook_event_name': 'PreToolUse'})
        turn.fire({**base, **call, 'hook_event_name': 'PostToolUse', 'tool_error': None, 'file_changes': [],
                   'tool_output': 'Here are the results from executing the command.\n<return-code>\n0\n'
                                  '</return-code>\n<output>\n\n</output>'})
    turn.fire({**base, 'hook_event_name': 'Stop', 'agent_stop_cause': 'end_turn', 'conversation': {
        'userPrompt': PROMPT, 'agentTextResponse': REPLY}})


TURNS = {'claude-code': turn_claude, 'cursor': turn_cursor, 'copilot': turn_copilot, 'codex': turn_codex,
         'augment': turn_augment}


def run_turn(tool, sandbox, gateway, commands, hook=None, session=None, t0=None, pre=True, env=None):
    """One turn of `commands` through the hook, its turn log and the Turn that timed it."""
    turn = Turn(hook or HOOKS[tool], env or env_for(sandbox, gateway), sandbox['project'])
    TURNS[tool](turn, sandbox, commands, session or str(uuid.uuid4()),
                t0 or datetime.now(timezone.utc), pre)
    return turn_log(gateway, tool), turn


def calls_by_command(body, commands):
    """Each command's one turn-log entry; a command missing or logged twice fails here."""
    entries = tool_entries(body)
    found = {}
    for command in commands:
        matched = [entry for entry in entries if command_of(entry) == command]
        assert len(matched) == 1, 'expected %r once, got %d in %s' % (command, len(matched), json.dumps(entries)[:3000])
        found[command] = matched[0]
    return found


def keep(test, tool, body):
    out = os.environ.get('UNBOUND_ACCOUNT_E2E_OUT')
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        (Path(out) / ('%s_%s.json' % (test, tool))).write_text(json.dumps(body, indent=2) + '\n')


def assert_no_secret(gateway):
    seen = gateway.everything()
    for secret in SECRETS:
        assert secret not in seen, '%r reached the gateway' % secret


# --- B1–B6: each platform's account, through every hook ----------------------------------------------------------


@pytest.mark.parametrize('tool', TOOLS)
def test_b1_a_push_to_a_named_remote_sends_that_remotes_repository(tool, accounts, gateway):
    commands = ['git push backup main', 'git push']
    body, _ = run_turn(tool, accounts, gateway, commands)
    keep('b1', tool, body)
    named, bare = (calls_by_command(body, commands)[c] for c in commands)
    assert named.get('pushed_repo') == 'acme-backup/app', json.dumps(named, indent=2)
    assert named.get('pushed_remote') == 'backup', json.dumps(named, indent=2)
    assert 'accounts' not in named and 'accounts' not in bare, json.dumps([named, bare], indent=2)
    # A bare push goes to origin, git's own default with nothing else configured.
    assert bare.get('pushed_repo') == 'acme/app', json.dumps(bare, indent=2)
    assert bare.get('pushed_remote') == 'origin', json.dumps(bare, indent=2)
    assert 'pushed' not in named and 'pushed' not in bare
    assert_no_secret(gateway)


@pytest.mark.parametrize('tool', TOOLS)
def test_b2_gh_sends_the_login_gh_holds_and_never_its_token(tool, accounts, gateway):
    command = 'gh pr create --title ship --body done'
    body, _ = run_turn(tool, accounts, gateway, [command])
    keep('b2', tool, body)
    entry = calls_by_command(body, [command])[command]
    assert entry.get('accounts') == [GH_ACCOUNT], json.dumps(entry, indent=2)
    assert 'pushed_repo' not in entry
    assert_no_secret(gateway)


@pytest.mark.parametrize('tool', TOOLS)
def test_b3b_an_edit_to_the_aws_config_leaves_the_earlier_call_unknown_not_the_edited_account(tool, accounts, gateway):
    """Accounts are read when the turn ends, so without the edit counting as a switch the call before it would be
    sent as the account the agent wrote in afterwards."""
    moved = '444444444444'
    before, after = 'aws --profile prod s3 ls', 'aws --profile prod sts get-caller-identity'
    edit = FileEdit(accounts['home'] / '.aws' / 'config', 'sso_account_id = %s' % PROD_ACCOUNT,
                    'sso_account_id = %s' % moved)
    body, _ = run_turn(tool, accounts, gateway, [before, edit, after])
    keep('b3b', tool, body)
    found = calls_by_command(body, [before, after])
    assert not found[before].get('accounts'), json.dumps(found[before], indent=2)
    assert found[after].get('accounts') == [{**AWS_PROD, 'account_id': moved}], json.dumps(found[after], indent=2)
    assert_no_secret(gateway)


@pytest.mark.parametrize('tool', TOOLS)
def test_b3_aws_sends_the_account_the_profile_names(tool, accounts, gateway):
    commands = ['aws --profile prod s3 ls', 'aws sts get-caller-identity']
    body, _ = run_turn(tool, accounts, gateway, commands)
    keep('b3', tool, body)
    named, default = (calls_by_command(body, commands)[c] for c in commands)
    assert named.get('accounts') == [AWS_PROD], json.dumps(named, indent=2)
    # No profile named: the default profile's role decides the account.
    assert default.get('accounts') == [AWS_DEFAULT], json.dumps(default, indent=2)
    assert_no_secret(gateway)


@pytest.mark.parametrize('tool', TOOLS)
def test_b4_kubectl_sends_the_cluster_of_the_context_it_used(tool, accounts, gateway):
    commands = ['kubectl --context prod get pods', 'kubectl get nodes']
    body, _ = run_turn(tool, accounts, gateway, commands)
    keep('b4', tool, body)
    named, current = (calls_by_command(body, commands)[c] for c in commands)
    assert named.get('accounts') == [KUBE_PROD], json.dumps(named, indent=2)
    assert current.get('accounts') == [KUBE_CURRENT], json.dumps(current, indent=2)
    assert_no_secret(gateway)


@pytest.mark.parametrize('tool', TOOLS)
def test_b5_az_sends_the_subscription_it_acted_in(tool, accounts, gateway):
    commands = ['az vm list --subscription "Acme Prod"', 'az group list', 'az account list']
    body, _ = run_turn(tool, accounts, gateway, commands)
    keep('b5', tool, body)
    named, default, local = (calls_by_command(body, commands)[c] for c in commands)
    assert named.get('accounts') == [AZURE_PROD], json.dumps(named, indent=2)
    # No subscription named: the one marked default in the active cloud.
    assert default.get('accounts') == [AZURE_PROD], json.dumps(default, indent=2)
    # Listing this machine's subscriptions acts in none of them.
    assert 'accounts' not in local, json.dumps(local, indent=2)
    assert_no_secret(gateway)


@pytest.mark.parametrize('tool', TOOLS)
def test_b6_a_push_to_ecr_sends_the_registry_and_the_aws_account_its_hostname_names(tool, accounts, gateway):
    commands = ['docker push %s' % ECR_IMAGE, 'docker push acme/app:1']
    body, _ = run_turn(tool, accounts, gateway, commands)
    keep('b6', tool, body)
    ecr, hub = (calls_by_command(body, commands)[c] for c in commands)
    assert ecr.get('accounts') == DOCKER_ECR, json.dumps(ecr, indent=2)
    assert hub.get('accounts') == [{'platform': 'docker', 'registry': 'docker.io', 'source': 'hostname'}], \
        json.dumps(hub, indent=2)
    assert_no_secret(gateway)


# --- B7: a switch later in the turn leaves earlier calls unknown -------------------------------------------------


@pytest.mark.parametrize('tool', TOOLS)
def test_b7_a_switch_later_in_the_turn_leaves_the_calls_it_moves_unknown(tool, accounts, gateway):
    moved = ['aws sts get-caller-identity', 'az group list', 'kubectl get nodes', 'gh pr list']
    # Named outright, so none of the switches below moves them.
    kept = {'aws --profile prod s3 ls': [AWS_PROD], 'kubectl --context prod get pods': [KUBE_PROD],
            'docker push %s' % ECR_IMAGE: DOCKER_ECR}
    switches = ['aws configure set region eu-west-1', 'az login', 'kubectl config use-context dev',
                'gh auth switch']
    commands = moved + list(kept) + switches
    body, _ = run_turn(tool, accounts, gateway, commands)
    keep('b7', tool, body)
    entries = calls_by_command(body, commands)
    for command in moved:
        # Withdrawn in place, so the entry may keep an empty list; either way no account is sent for it.
        assert not entries[command].get('accounts'), '%s: %s' % (command, json.dumps(entries[command], indent=2))
    for command, expected in kept.items():
        assert entries[command].get('accounts') == expected, '%s: %s' % (command, json.dumps(entries[command]))
    for command in switches:
        # A gh auth call is itself a gh call, signed in as whoever gh holds when the turn ends: the one switched to.
        expected = [GH_ACCOUNT] if command.startswith('gh ') else None
        assert entries[command].get('accounts') == expected, '%s: %s' % (command, json.dumps(entries[command]))
    assert_no_secret(gateway)


# --- B8: no credential reaches the gateway, while every platform resolves ----------------------------------------


@pytest.mark.parametrize('tool', TOOLS)
def test_b8_every_platform_resolves_and_no_credential_reaches_the_gateway(tool, accounts, gateway):
    commands = [command for command, _ in PLATFORM_CALLS] + ['git push backup main']
    body, _ = run_turn(tool, accounts, gateway, commands)
    entries = calls_by_command(body, commands)
    for command, expected in PLATFORM_CALLS:
        assert entries[command].get('accounts') == expected, '%s: %s' % (command, json.dumps(entries[command]))
    # Nothing from any credential file, in any request the hook made: policy checks, turn log, anything else.
    assert gateway.requests, 'the hook sent nothing'
    assert_no_secret(gateway)


# --- B9, B12: everything else is as the old hook sent it ---------------------------------------------------------

_ISO = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?')
_UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)
# Values that differ between any two runs of the same hook: when it ran, and how long each step took.
_VOLATILE = frozenset({'call_ts', 'duration', 'duration_ms', 'elapsed', 'elapsed_ms', 'latency_ms'})


def _normalise(value, root):
    if isinstance(value, dict):
        return {key: ('<volatile>' if key in _VOLATILE else _normalise(item, root)) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalise(item, root) for item in value]
    if isinstance(value, str):
        text = value
        for spelling in {str(root), str(root).replace('\\', '/'), os.path.realpath(str(root))}:
            text = text.replace(spelling, '<root>')
        if text != value or not text.startswith('{'):
            return _UUID.sub('<uuid>', _ISO.sub('<ts>', text))
        # A JSON document inside a string (the turn log's assistant message) is compared as data.
        try:
            return json.dumps(_normalise(json.loads(text), root), sort_keys=True)
        except ValueError:
            return _UUID.sub('<uuid>', _ISO.sub('<ts>', text))
    return value


def _without_new_keys(body):
    for entry in tool_entries(body):
        for key in NEW_KEYS:
            entry.pop(key, None)
    return body


def _without_host_keys(body):
    """The body without the host keys, after checking the turn sent its host."""
    assert body.get('git_host'), 'the PR hook sent no host for the turn'
    body.pop('git_host', None)
    for entry in tool_entries(body):
        for key in HOST_KEYS:
            entry.pop(key, None)
        for push in entry.get('pushed') or []:
            push.pop('host', None)
    return body


def _without_dropped_keys(body):
    for entry in tool_entries(body):
        for key in DROPPED_KEYS:
            entry.pop(key, None)
    return body


def _without_brand(tool, body, checks):
    """Cursor's hook names which brand ran it on the turn and each check; with no version sent, that is Cursor."""
    if tool != 'cursor':
        return
    assert body.pop('client_brand', None) == 'cursor', 'the PR hook sent no brand on the turn'
    for check in checks:
        metadata = check['pre_tool_use_data']['metadata']
        assert metadata.pop('client_brand', None) == 'cursor', 'the PR hook sent no brand on a check'


def _same_turn_twice(tool, tmp_path, gateway_factory, commands, pre=True):
    """The turn log and policy checks the PR hook and the staging hook send for one identical turn."""
    # One session for both, but each run's own clock: the hook drops transcript lines older than the prompt it saw.
    session, results = str(uuid.uuid4()), {}
    for version in ('pr', 'staging'):
        root = tmp_path / version
        box = _sandbox_at(root)
        capture = gateway_factory()
        try:
            hook = HOOKS[tool] if version == 'pr' else staging_hook(tool, tmp_path)
            body, turn = run_turn(tool, box, capture, commands, hook=hook, session=session, pre=pre)
            checks = [r['body'] for r in capture.requests if 'pretool' in r['path']]
            if version == 'pr':
                _without_brand(tool, body, checks)
            results[version] = {'body': _normalise(body, root), 'checks': _normalise(checks, root), 'turn': turn,
                                'paths': sorted({r['path'] for r in capture.requests})}
        finally:
            capture.close()
    return results


def _sandbox_at(root):
    """The same sandbox as the fixtures build, at a path the caller picks, so two runs differ only in their root."""
    home, project, tmp, bin_dir = root / 'home', root / 'project', root / 'tmp', root / 'bin'
    for folder in (home / '.ssh', home / '.unbound', project, tmp, bin_dir):
        folder.mkdir(parents=True)
    (home / '.unbound' / 'config.json').write_text(json.dumps({'device_token': 'test-key'}))
    _write_accounts(home)
    _git(project, home, 'init', '-q', '-b', 'main')
    _git(project, home, 'remote', 'add', 'origin', 'https://github.com/acme/app.git')
    _git(project, home, 'remote', 'add', 'backup', 'https://github.com/acme-backup/app.git')
    _add_tools(bin_dir)
    return {'root': root, 'home': home, 'project': project, 'tmp': tmp, 'bin': bin_dir}


@pytest.fixture
def gateways():
    from tests.test_transfer_e2e import Capture
    return Capture


@pytest.mark.parametrize('tool', TOOLS)
def test_b9_a_turn_with_no_platform_command_is_sent_exactly_as_before(tool, tmp_path, gateways):
    commands = ['ls -la', 'npm test', 'echo "deploy notes" > notes.txt']
    results = _same_turn_twice(tool, tmp_path, gateways, commands)
    pr, staging = results['pr'], results['staging']
    assert pr['paths'] == staging['paths']
    for entry in tool_entries(pr['body']):
        assert not NEW_KEYS & set(entry), json.dumps(entry, indent=2)
    before = _without_dropped_keys(staging['body'])
    assert _without_host_keys(pr['body']) == before, _diff(pr['body'], before)


@pytest.mark.parametrize('tool', TOOLS)
def test_b9_a_platform_turn_differs_from_before_only_in_the_account_keys(tool, tmp_path, gateways):
    commands = [command for command, _ in PLATFORM_CALLS] + ['git push backup main']
    results = _same_turn_twice(tool, tmp_path, gateways, commands)
    pr, staging = results['pr'], results['staging']
    assert any(NEW_KEYS & set(entry) for entry in tool_entries(pr['body'])), 'the PR hook resolved nothing'
    before = _without_dropped_keys(staging['body'])
    assert _without_new_keys(_without_host_keys(pr['body'])) == before, _diff(pr['body'], before)


@pytest.mark.parametrize('tool', TOOLS)
def test_b12_the_policy_check_is_sent_exactly_as_before(tool, tmp_path, gateways):
    commands = [command for command, _ in PLATFORM_CALLS] + ['git push backup main']
    results = _same_turn_twice(tool, tmp_path, gateways, commands)
    pr, staging = results['pr'], results['staging']
    assert pr['checks'], 'the hook sent no policy check'
    assert pr['checks'] == staging['checks'], _diff(pr['checks'], staging['checks'])
    assert 'accounts' not in json.dumps(pr['checks'])


def _diff(left, right):
    import difflib
    a = json.dumps(left, indent=1, sort_keys=True).splitlines()
    b = json.dumps(right, indent=1, sort_keys=True).splitlines()
    return '\n'.join(list(difflib.unified_diff(b, a, 'staging', 'pr', lineterm='', n=2))[:120])


# --- B10: a broken configuration never breaks the turn -----------------------------------------------------------


def _break(home, how):
    files = [home / '.aws' / 'config', home / '.kube' / 'config', home / '.azure' / 'azureProfile.json',
             _gh_hosts(home)]
    for path in files:
        if how == 'garbage':
            path.write_bytes(b'\x00\xff\xfe[[[ not: a: config\n\x89PNG\r\n' * 64)
        elif WINDOWS:
            # chmod only sets the read-only flag on Windows; a deny entry is what stops a read.
            subprocess.run(['icacls', str(path), '/deny', '%s:(R)' % os.environ['USERNAME']], check=True,
                           capture_output=True)
        else:
            path.chmod(0)
    if how == 'unreadable':
        for path in files:
            with pytest.raises(OSError):
                path.read_bytes()
    return files


def _mend(files):
    for path in files:
        if WINDOWS:
            subprocess.run(['icacls', str(path), '/remove:d', os.environ['USERNAME']], capture_output=True)
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)


@pytest.mark.parametrize('how', ['garbage', 'unreadable'])
@pytest.mark.parametrize('tool', TOOLS)
def test_b10_a_corrupt_or_unreadable_config_sends_the_turn_and_no_account_for_that_platform(tool, how, accounts,
                                                                                          gateway):
    if how == 'unreadable' and hasattr(os, 'geteuid') and os.geteuid() == 0:
        pytest.skip('root reads any file')
    if how == 'unreadable' and WINDOWS:
        import ctypes
        if ctypes.windll.shell32.IsUserAnAdmin():
            pytest.skip('an elevated session reads through a deny entry')
    broken = _break(accounts['home'], how)
    try:
        if how == 'unreadable':
            # The CLI the hook asks must be unable to read it too, or the file is not unreadable to it.
            kubeconfig = accounts['home'] / '.kube' / 'config'
            seen = subprocess.run([shutil.which('kubectl'), 'config', 'view', '--kubeconfig', str(kubeconfig)],
                                  capture_output=True, text=True, env=env_for(accounts, gateway))
            assert seen.returncode != 0, 'kubectl still reads the unreadable kubeconfig: %s' % seen.stdout[:200]
        commands = ['aws --profile prod s3 ls', 'kubectl get nodes', 'az group list', 'gh pr list',
                    'git push backup main']
        body, _ = run_turn(tool, accounts, gateway, commands)
    finally:
        _mend(broken)
    entries = calls_by_command(body, commands)
    for command in commands[:-1]:
        assert 'accounts' not in entries[command], '%s: %s' % (command, json.dumps(entries[command], indent=2))
    # One platform's broken file says nothing about another's.
    assert entries[commands[-1]].get('pushed_repo') == 'acme-backup/app', json.dumps(entries[commands[-1]], indent=2)
    assert_no_secret(gateway)


# --- B11: fifty account commands in one turn stay inside the lookup budget ----------------------------------------


@pytest.mark.parametrize('tool', TOOLS)
def test_b11_fifty_account_commands_cost_at_most_the_lookup_budget_over_the_old_hook(tool, tmp_path, gateways):
    commands = []
    for i in range(10):
        commands += ['git push backup step%d' % i, 'kubectl get pods -n ns%d' % i, 'gh pr view %d' % (i + 1),
                     'aws --profile prod s3 ls s3://bucket-%d' % i, 'docker push %s%d' % (ECR_IMAGE, i)]
    session, timings = str(uuid.uuid4()), {}
    for version in ('staging', 'pr'):
        root = tmp_path / version
        box = _sandbox_at(root)
        capture = gateways()
        try:
            hook = HOOKS[tool] if version == 'pr' else staging_hook(tool, tmp_path)
            # Only the events that log a call; the policy checks are B12's concern and only slow this down.
            body, turn = run_turn(tool, box, capture, commands, hook=hook, session=session, pre=False)
            timings[version] = (turn.seconds, turn.last)
            if version == 'pr':
                entries = calls_by_command(body, commands)
                unresolved = [c for c in commands if not (entries[c].get('accounts') or entries[c].get('pushed_repo'))]
                assert not unresolved, 'unresolved within the budget: %s' % unresolved
        finally:
            capture.close()
    (pr_total, pr_last), (staging_total, staging_last) = timings['pr'], timings['staging']
    # Every lookup shares one turn budget, so the whole turn may cost at most that much more than before, with
    # room for the noise of 51 process starts on a loaded machine.
    assert pr_total - staging_total < TURN_BUDGET + 0.15 * len(commands), timings
    assert pr_last - staging_last < TURN_BUDGET + 2, timings


# --- B13: a push chained after another command in a line that exited 0 ------------------------------------------


@pytest.mark.parametrize('tool', TOOLS)
def test_b13_a_push_chained_after_another_command_sends_its_repository(tool, accounts, gateway):
    """`git add && git commit && git push` only exits 0 when the push ran, so it is read as run wherever the agent
    reports the exit. Cursor reports none, so its chained push stays as unknown as before."""
    commands = ['git status && git push backup main',
                'git add -A && git commit -m "$(cat <<\'EOF\'\nship it\nEOF\n)" && git push']
    body, _ = run_turn(tool, accounts, gateway, commands)
    keep('b13', tool, body)
    named, bare = (calls_by_command(body, commands)[c] for c in commands)
    if tool == 'cursor':
        assert 'pushed_repo' not in named and 'pushed_repo' not in bare, json.dumps([named, bare], indent=2)
        return
    assert named.get('pushed_repo') == 'acme-backup/app', json.dumps(named, indent=2)
    assert bare.get('pushed_repo') == 'acme/app', json.dumps(bare, indent=2)
    assert 'accounts' not in named and 'accounts' not in bare, json.dumps([named, bare], indent=2)
    assert_no_secret(gateway)


@pytest.mark.parametrize('tool', [tool for tool in TOOLS if tool != 'cursor'])
def test_b18_a_commit_and_push_sends_the_repository_and_github_login_and_no_committer_email(tool, accounts, gateway):
    """The committer email is personal data nothing reads: a commit-and-push line sends where the push went and
    the GitHub login, and no `git` account. Cursor reports no exit, so its chained push stays unknown (B13)."""
    command = ('git add -A && git commit -m "ship it" && git push backup main '
               '&& gh pr create --title ship --body done')
    body, _ = run_turn(tool, accounts, gateway, [command])
    keep('b18', tool, body)
    entry = calls_by_command(body, [command])[command]
    assert entry.get('pushed_repo') == 'acme-backup/app', json.dumps(entry, indent=2)
    assert entry.get('pushed_remote') == 'backup', json.dumps(entry, indent=2)
    assert entry.get('accounts') == [GH_ACCOUNT], json.dumps(entry, indent=2)
    assert EMAIL not in json.dumps(entry), json.dumps(entry, indent=2)
    assert_no_secret(gateway)


# --- B19–B22: the repository a gh call acted on -------------------------------------------------------------------


@pytest.mark.parametrize('tool', TOOLS)
def test_b19_a_gh_call_sends_the_repository_it_acted_on(tool, accounts, gateway):
    """gh reads the checkout's remote for a repo command and for `gh api`'s placeholders; `owner`/`name` fields
    name one outright. A call that acts on no repository sends none, and the login is sent as before."""
    expected = {
        'gh pr create --title ship --body done': 'acme/app',
        "gh api graphql -F owner={owner} -F name={repo} -f query='query($owner:String!,$name:String!){repository(owner:$owner,name:$name){id}}'": 'acme/app',
        "gh api graphql -f owner=acme -f name=app -f query='query($owner:String!,$name:String!){repository(owner:$owner,name:$name){id}}'": 'acme/app',
        'gh pr view 7 -R acme-backup/app': 'acme-backup/app',
        'gh repo list': None,
        'gh search repos app': None,
        'gh api user': None,
    }
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    keep('b19', tool, body)
    entries = calls_by_command(body, list(expected))
    for command, repo in expected.items():
        assert entries[command].get('gh_repo') == repo, '%s: %s' % (command, json.dumps(entries[command], indent=2))
        assert 'pushed_repo' not in entries[command], json.dumps(entries[command], indent=2)
    assert entries['gh pr create --title ship --body done'].get('accounts') == [GH_ACCOUNT]
    assert_no_secret(gateway)


@pytest.mark.parametrize('tool', TOOLS)
def test_b20_a_gh_repository_option_that_cannot_be_read_sends_no_repository(tool, accounts, gateway):
    commands = ['gh pr list -R "$(cat repo.txt)"', 'gh repo view "$(cat owner.txt)/app"', 'gh pr view "$(cat pr.txt)"',
                'gh api graphql -f owner={owner} -f name=app -f query=q']
    body, _ = run_turn(tool, accounts, gateway, commands)
    for command, entry in calls_by_command(body, commands).items():
        assert 'gh_repo' not in entry, '%s: %s' % (command, json.dumps(entry, indent=2))


@pytest.mark.parametrize('tool', TOOLS)
@pytest.mark.parametrize('remote', [None, '/srv/git/app.git'], ids=['no-checkout', 'unreadable-remote'])
def test_b21_a_gh_call_with_no_readable_checkout_sends_no_repository(tool, remote, sandbox, warm_tools, gateway):
    home, project = sandbox['home'], sandbox['project']
    _write_accounts(home)
    _add_tools(sandbox['bin'])
    if remote:
        _git(project, home, 'init', '-q', '-b', 'main')
        _git(project, home, 'remote', 'add', 'origin', remote)
    commands = ['gh pr create --title ship --body done', 'gh api repos/{owner}/{repo}/pulls']
    body, _ = run_turn(tool, sandbox, gateway, commands)
    for command, entry in calls_by_command(body, commands).items():
        assert 'gh_repo' not in entry, '%s: %s' % (command, json.dumps(entry, indent=2))


@pytest.mark.parametrize('tool', TOOLS)
def test_b22_a_remote_change_later_in_the_turn_leaves_the_checkouts_repository_unknown(tool, accounts, gateway):
    """The checkout's remote is read when the turn ends, after the change; a repository named outright stays."""
    commands = ['gh pr view 7', 'gh pr view 7 -R acme/app',
                'git remote set-url origin https://github.com/other/app.git']
    body, _ = run_turn(tool, accounts, gateway, commands)
    entries = calls_by_command(body, commands)
    assert 'gh_repo' not in entries['gh pr view 7'], json.dumps(entries['gh pr view 7'], indent=2)
    assert entries['gh pr view 7 -R acme/app'].get('gh_repo') == 'acme/app'


@pytest.mark.parametrize('tool', TOOLS)
def test_b23_a_gh_call_names_the_repository_on_the_host_it_reached(tool, accounts, gateway):
    """A filled `gh api` endpoint names its own repository; a bare OWNER/REPO lives on GH_HOST; a placeholder
    repository on another host than the API host is not the one the call reached."""
    expected = {
        'gh api repos/{owner}/other': 'acme/other',
        'gh api --hostname ghe.acme.io repos/{owner}/{repo}': None,
        'GH_HOST=ghe.acme.io gh pr view 7 -R acme/app': 'ghe.acme.io/acme/app',
        'GH_HOST=ghe.acme.io GH_REPO=acme/app gh pr list': 'ghe.acme.io/acme/app',
    }
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b24_a_gh_call_names_no_repository_it_did_not_act_on(tool, accounts, gateway):
    """`owner`/`name` fields name a repository only in a GraphQL call; a bare REPO is the signed-in user's, which can't
    be read offline; `gh repo set-default` picks the checkout remote ahead of gh's name order."""
    _git(accounts['project'], accounts['home'], 'config', 'remote.backup.gh-resolved', 'base')
    expected = {
        'gh api user -X GET -f owner=acme -f name=app': None,
        'gh repo view scratch': None,
        'gh repo delete scratch --yes': None,
        'gh pr create --title ship --body done': 'acme-backup/app',
    }
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b25_a_gh_repo_operand_after_a_flag_and_a_later_set_default(tool, accounts, gateway):
    """A no-value flag before a `gh repo` operand leaves it the operand; `gh repo set-default` later in the turn moves
    what an earlier call read from the checkout."""
    expected = {
        'gh pr view 7': None,
        'gh repo view -w acme-backup/app': 'acme-backup/app',
        'gh repo archive -y scratch': None,
        'gh repo set-default acme-backup/app': 'acme-backup/app',
    }
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b26_gh_repo_steers_only_a_command_that_reads_the_checkout(tool, accounts, gateway):
    expected = {
        'GH_REPO=acme-backup/app gh repo list': None,
        'GH_REPO=acme-backup/app gh repo create acme/new --private': 'acme/new',
        'GH_REPO=acme-backup/app gh pr list': 'acme-backup/app',
    }
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b27_a_gh_call_off_any_repository_sends_none(tool, accounts, gateway):
    """GraphQL `owner`/`name` fields name a repository only when the query looks one up with them; an org, user or
    owner option moves a repository command off the checkout."""
    # `gh secret` refuses a checkout with more than one remote.
    _git(accounts['project'], accounts['home'], 'remote', 'remove', 'backup')
    expected = {
        "gh api graphql -f owner=acme -f name=app -f query='query($owner:String!,$name:String!){search(query:$owner,"
        "type:USER,first:1){issueCount} user(login:$name){id}}'": None,
        'gh secret set NPM_TOKEN --org acme-corp': None,
        'gh variable list -o acme-corp': None,
        'gh attestation verify build.tgz --owner other': None,
        'gh secret set NPM_TOKEN': 'acme/app',
    }
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b28_a_gh_call_sends_no_repository_gh_may_not_have_picked(tool, accounts, gateway):
    """gh skips remotes on hosts it isn't signed in to, which can't be read here, so a checkout whose remotes span
    hosts sends nothing; a repository lookup inside a GraphQL comment names nothing."""
    _git(accounts['project'], accounts['home'], 'remote', 'add', 'upstream', 'git@gitlab.com:x/y.git')
    expected = {
        'gh pr create --title ship --body done': None,
        "gh api graphql -f owner=acme -f name=app -f query='# repository(owner:$owner,name:$name)\n{viewer{login}}'": None,
        'gh pr view 7 -R acme/app': 'acme/app',
    }
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b29_a_gh_repo_operand_after_the_option_delimiter_and_graphql_string_text(tool, accounts, gateway):
    """A `gh repo` operand after `--` is still the one it names; a repository lookup inside a GraphQL string names
    nothing, and a `#` inside a string starts no comment."""
    expected = {
        'gh repo view -- acme/other': 'acme/other',
        "gh api graphql -f owner=acme -f name=app -f query='query{search(query:\"repository(owner:$owner,name:$name)\","
        "type:REPOSITORY,first:1){repositoryCount}}'": None,
        "gh api graphql -f owner=acme -f name=app -f query='query($owner:String!,$name:String!){a:search(query:\"#1\","
        "type:ISSUE,first:1){issueCount} repository(owner:$owner,name:$name){id}}'": 'acme/app',
    }
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b30_a_git_config_write_to_gh_resolved_withdraws_the_checkout_repository(tool, accounts, gateway):
    """Setting or unsetting `remote.<name>.gh-resolved` moves what gh reads from the checkout, as set-default does."""
    commands = ['gh pr view 1', 'git config remote.origin.gh-resolved base', 'gh pr view 2',
                'git config --unset remote.origin.gh-resolved', 'gh pr view 3 -R acme/app']
    body, _ = run_turn(tool, accounts, gateway, commands)
    entries = calls_by_command(body, commands)
    assert {command: entries[command].get('gh_repo') for command in commands if command.startswith('gh')} == {
        'gh pr view 1': None, 'gh pr view 2': None, 'gh pr view 3 -R acme/app': 'acme/app'}


@pytest.mark.parametrize('tool', TOOLS)
def test_b31_an_unread_operand_that_is_no_url_keeps_the_checkout(tool, accounts, gateway):
    """A tag or a label the walk can't read is no repository, so the call keeps the checkout's login and repository;
    an unread `gh pr` operand may be a URL, so it sends no repository but keeps the checkout's login."""
    commands = ['gh release create "$(cat VERSION)"', 'gh label create "$(cat name)"', 'gh pr view "$(cat url)"']
    body, _ = run_turn(tool, accounts, gateway, commands)
    entries = calls_by_command(body, commands)
    assert {command: (entries[command].get('gh_repo'), entries[command].get('accounts')) for command in commands} == {
        'gh release create "$(cat VERSION)"': ('acme/app', [GH_ACCOUNT]),
        'gh label create "$(cat name)"': ('acme/app', [GH_ACCOUNT]),
        'gh pr view "$(cat url)"': (None, [GH_ACCOUNT])}


@pytest.mark.parametrize('tool', TOOLS)
def test_b32_a_bare_repository_with_only_an_enterprise_login_sends_none(tool, accounts, gateway):
    """With GH_HOST unset and hosts.yml holding one enterprise host, gh sends a bare `OWNER/REPO` there, which the
    hook can't read, so it sends nothing; a repository naming its host is still sent."""
    _gh_hosts(accounts['home']).write_text(GH_HOSTS.replace('github.com:', 'github.acme.com:'))
    expected = {
        'gh pr view 7 -R acme/app': None,
        "gh api graphql -f owner=acme -f name=app -f query='query($owner:String!,$name:String!){repository(owner:"
        "$owner,name:$name){id}}'": None,
        'gh pr view 7 -R github.acme.com/acme/app': 'github.acme.com/acme/app',
    }
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b33_an_option_value_spelled_like_an_org_option_keeps_the_checkout(tool, accounts, gateway):
    """`--body -oXYZ` is the secret's value, not `-o XYZ`, so the call still acts on the checkout's repository."""
    # `gh secret` refuses a checkout with more than one remote.
    _git(accounts['project'], accounts['home'], 'remote', 'remove', 'backup')
    expected = {'gh secret set KEY --body -oXYZ': 'acme/app', 'gh secret set KEY -b x -oacme-corp': None}
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
@pytest.mark.parametrize('default', ['origin', 'ghe'])
def test_b34_a_saved_default_among_remotes_on_two_hosts_sends_no_repository(tool, default, accounts, gateway):
    """gh drops remotes off GH_HOST, or on hosts it isn't signed in to, before it reads set-default; which hosts those
    are can't be read here, so a saved default among remotes on two hosts is sent as no repository."""
    _git(accounts['project'], accounts['home'], 'remote', 'add', 'ghe', 'https://ghe.acme.io/acme/app.git')
    _git(accounts['project'], accounts['home'], 'config', 'remote.%s.gh-resolved' % default, 'base')
    expected = {'GH_HOST=ghe.acme.io gh pr view 1': None, 'gh pr view 2': None, 'gh pr view 3 -R acme/app': 'acme/app'}
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b35_a_file_a_gh_repo_action_names_is_no_repository(tool, accounts, gateway):
    """`gh repo deploy-key add keys/id.pub` acts on the checkout's repository, not on `keys/id.pub`."""
    expected = {
        'gh repo deploy-key add keys/id.pub': 'acme/app',
        'gh repo deploy-key add keys/id.pub -R acme/other': 'acme/other',
    }
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b36_a_graphql_call_that_picks_an_operation_or_skips_the_lookup_sends_no_repository(tool, accounts, gateway):
    """An operationName picks one operation of several, which need not be the one that looks the repository up, and a
    `@skip` or `@include` may drop the lookup."""
    command = ("gh api graphql -f operationName=A -f owner=acme -f name=app -f query='query A{viewer{login}} "
               "query B($owner:String!,$name:String!){repository(owner:$owner,name:$name){id}}'")
    skipped = ("gh api graphql -f owner=acme -f name=app -f query='query($owner:String!,$name:String!){repository("
               "owner:$owner,name:$name) @skip(if:true) {id} viewer{login}}'")
    piped = ("gh api graphql --input body.json -f owner=acme -f name=app -f query='query($owner:String!,$name:String!)"
             "{repository(owner:$owner,name:$name){id}}'")
    body, _ = run_turn(tool, accounts, gateway, [command, skipped, piped])
    entries = calls_by_command(body, [command, skipped, piped])
    assert [entries[c].get('gh_repo') for c in (command, skipped, piped)] == [None, None, None]


@pytest.mark.parametrize('tool', TOOLS)
@pytest.mark.parametrize('remote', ['git@gitlab.com:team/app.git', 'git@github.com-work:acme/app.git',
                                    'https://acme.ghe.com/acme/app.git'])
def test_b37_a_checkout_on_a_host_gh_cannot_sign_in_to_sends_no_repository(tool, remote, accounts, gateway):
    """gh refuses a checkout whose remote is on a host it holds no login for, an unmapped ssh alias and a ghe.com
    tenant included."""
    for name in ('origin', 'backup'):
        _git(accounts['project'], accounts['home'], 'remote', 'remove', name)
    _git(accounts['project'], accounts['home'], 'remote', 'add', 'origin', remote)
    expected = {'gh pr view 1': None, 'gh pr view 2 -R acme/app': 'acme/app'}
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b38_withdrawal_keeps_a_named_repository_another_user_withdraws_and_help_acts_on_none(tool, accounts, gateway):
    """A remote change drops the checkout's repository and keeps a later named one in the same command; another
    user's write to this checkout's gh-resolved moves it too; a help request acts on no repository."""
    chained = 'gh pr view 1; gh pr view 2 -R acme/other; git remote set-url origin https://github.com/x/y.git'
    commands = [chained, 'gh pr view 3', 'sudo -u builder git config remote.upstream.gh-resolved base',
                'gh pr view --help', 'gh pr view 4 -h']
    body, _ = run_turn(tool, accounts, gateway, commands)
    entries = calls_by_command(body, commands)
    assert {command: entries[command].get('gh_repo') for command in commands if 'git config' not in command} == {
        chained: 'acme/other', 'gh pr view 3': None, 'gh pr view --help': None, 'gh pr view 4 -h': None}


@pytest.mark.parametrize('tool', TOOLS)
def test_b39_a_help_word_as_an_option_value_is_no_help_request(tool, accounts, gateway):
    """`--title -h` is the title, so the call still acts on the checkout's repository."""
    expected = {'gh pr create --title -h --body done': 'acme/app', 'gh pr create --body done -h': None}
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b40_a_repo_create_switch_before_the_name_and_a_refused_repo_flag(tool, accounts, gateway):
    """`--public` takes no value, so the name after it is the repository created; `gh repo view` has no `-R`, so gh
    refuses a call that gives one and it acts on no repository."""
    expected = {'gh repo create --public acme/new': 'acme/new', 'gh repo view acme/old -R acme/new': None}
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b41_gh_repo_steering_and_attestation(tool, accounts, gateway):
    """The `gh repo` operand actions take no `-R`, so GH_REPO doesn't steer them; `gh attestation` never reads the
    checkout."""
    expected = {'gh attestation verify build.tgz': None,
                'gh attestation verify build.tgz --repo acme/other': 'acme/other',
                'GH_REPO=acme/other gh repo view': 'acme/app'}
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
@pytest.mark.parametrize('action, withdraws', [('gh repo create acme/x --source . --private', True),
                                               ('gh repo fork', True), ('gh repo fork acme/app --remote', True),
                                               ('gh repo set-default -h', False)])
def test_b43_a_gh_action_that_adds_a_remote_withdraws_the_checkout_repository(tool, action, withdraws, accounts,
                                                                               gateway):
    """`create --source` and a fork of the checkout add a remote, as a git remote write does; `set-default -h` is
    help and changes nothing."""
    commands = ['gh pr view 1', action, 'gh pr view 2 -R acme/app']
    body, _ = run_turn(tool, accounts, gateway, commands)
    entries = calls_by_command(body, commands)
    assert [entries['gh pr view 1'].get('gh_repo'), entries['gh pr view 2 -R acme/app'].get('gh_repo')] == [
        None if withdraws else 'acme/app', 'acme/app']


@pytest.mark.parametrize('tool', TOOLS)
def test_b42_gh_variable_and_secret_skip_the_saved_default(tool, accounts, gateway):
    """`gh variable` takes gh's name order without set-default, and `gh secret` refuses more than one remote."""
    _git(accounts['project'], accounts['home'], 'config', 'remote.backup.gh-resolved', 'base')
    expected = {'gh variable list': 'acme/app', 'gh secret list': None, 'gh pr list': 'acme-backup/app'}
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: entry.get('gh_repo') for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b44_an_unreadable_or_malformed_repository_url_sends_no_repository(tool, accounts, gateway):
    """A URL with an unexpanded part, a malformed one or one with an empty owner names no repository, and the call
    keeps its login; a bare `gh pr` only prints help, so it acts on no repository."""
    expected = {"gh pr view 'https://github.com/$ORG/r/pull/1'": (None, [GH_ACCOUNT]),
                "gh pr view 1 -R 'https://[x/o/r'": (None, [GH_ACCOUNT]),
                'gh pr view https://github.com//r/pull/1': (None, [GH_ACCOUNT]),
                'gh pr': (None, [GH_ACCOUNT])}
    body, _ = run_turn(tool, accounts, gateway, list(expected))
    entries = calls_by_command(body, list(expected))
    assert {command: (entry.get('gh_repo'), entry.get('accounts')) for command, entry in entries.items()} == expected


@pytest.mark.parametrize('tool', TOOLS)
def test_b45_gh_ranks_remote_names_without_case(tool, accounts, gateway):
    """gh lowercases a remote's name before ranking it, so `Upstream` comes before `origin`."""
    _git(accounts['project'], accounts['home'], 'remote', 'add', 'Upstream', 'https://github.com/acme-up/app.git')
    body, _ = run_turn(tool, accounts, gateway, ['gh pr view 1'])
    assert calls_by_command(body, ['gh pr view 1'])['gh pr view 1'].get('gh_repo') == 'acme-up/app'


def _claude_turn_with_failures(sandbox, gateway, commands, failed, responses=None, tool='Bash'):
    """One Claude Code turn of `tool` calls where each command in `failed` is reported through PostToolUseFailure,
    and any in `responses` succeeds with that tool_response."""
    session, t0 = str(uuid.uuid4()), datetime.now(timezone.utc)
    turn = Turn(HOOKS['claude-code'], env_for(sandbox, gateway), sandbox['project'])
    project = str(sandbox['project'])
    transcript = sandbox['home'] / '.claude' / 'projects' / 'project' / ('%s.jsonl' % session)
    base = {'session_id': session, 'transcript_path': str(transcript), 'cwd': project, 'permission_mode': 'default'}
    turn.fire({**base, 'hook_event_name': 'UserPromptSubmit', 'prompt': PROMPT})
    lines = [{'type': 'user', 'sessionId': session, 'cwd': project, 'timestamp': _stamp(t0, 1), 'uuid': 'u0',
              'message': {'role': 'user', 'content': PROMPT}}]
    for i, command in enumerate(commands):
        tool_id = 'toolu_fail_%02d' % i
        call = {**base, 'tool_name': tool, 'tool_input': {'command': command}, 'tool_use_id': tool_id}
        if command in failed:
            turn.fire({**call, 'hook_event_name': 'PostToolUseFailure', 'error': 'Exit code 1'})
        else:
            turn.fire({**call, 'hook_event_name': 'PostToolUse', 'tool_response': (responses or {}).get(command, {
                'stdout': '', 'stderr': '', 'interrupted': False, 'isImage': False})})
        lines += [
            {'type': 'assistant', 'sessionId': session, 'cwd': project, 'timestamp': _stamp(t0, 2 + 2 * i),
             'uuid': 'a%d' % i, 'message': {'id': 'msg_%d' % i, 'role': 'assistant', 'model': 'claude-sonnet-4-5',
                                             'content': [{'type': 'tool_use', 'id': tool_id, 'name': tool,
                                                          'input': {'command': command}}],
                                             'usage': {'input_tokens': 10, 'output_tokens': 5}}},
            {'type': 'user', 'sessionId': session, 'cwd': project, 'timestamp': _stamp(t0, 3 + 2 * i),
             'uuid': 'r%d' % i, 'message': {'role': 'user', 'content': [
                 {'type': 'tool_result', 'tool_use_id': tool_id, 'content': '', 'is_error': command in failed}]}}]
    write_jsonl(transcript, lines)
    turn.fire({**base, 'hook_event_name': 'Stop', 'stop_hook_active': False, 'last_assistant_message': REPLY})
    return calls_by_command(turn_log(gateway, 'claude-code'), commands)


def test_b14_a_push_after_a_failed_command_stays_unknown(accounts, gateway):
    """How far a failed command got, and so the folder the next call starts in, is not known; the push after it is
    not resolved in a guessed folder."""
    commands = ['cd sub && npm test', 'git push backup main']
    calls = _claude_turn_with_failures(accounts, gateway, commands, {'cd sub && npm test'})
    push = calls['git push backup main']
    assert 'pushed_repo' not in push and 'accounts' not in push, json.dumps(push, indent=2)


def test_b15_claude_code_does_not_read_a_reinterpreted_exit_as_success(accounts, gateway):
    """Claude Code reports exit 1 of a trailing grep as "no matches", so a commit that failed and stopped the push
    still arrives as PostToolUse; that push, and one it reinterpreted outright, stay unknown."""
    grep = 'git add -A && git commit -m x && git push backup main 2>&1 | grep -i error'
    noted = 'git status && git push backup main'
    calls = _claude_turn_with_failures(accounts, gateway, [grep, noted], set(), responses={noted: {
        'stdout': '', 'stderr': '', 'interrupted': False, 'isImage': False,
        'returnCodeInterpretation': 'No matches found'}})
    for command in (grep, noted):
        assert 'pushed_repo' not in calls[command], json.dumps(calls[command], indent=2)


def test_b16_a_call_backgrounded_while_it_ran_is_not_read_as_exited_0(accounts, gateway):
    """Moved to the background part-way, a call arrives as PostToolUse with no exit; its chained push stays unknown."""
    command = 'npm run build && git push backup main'
    calls = _claude_turn_with_failures(accounts, gateway, [command], set(), responses={command: {
        'stdout': '', 'stderr': '', 'interrupted': False, 'isImage': False, 'backgroundTaskId': 'b1'}})
    assert 'pushed_repo' not in calls[command], json.dumps(calls[command], indent=2)


def test_b17_a_claude_code_powershell_exit_0_is_not_read_as_the_chain_running(accounts, gateway):
    """The PowerShell tool exits with $LASTEXITCODE, which stays 0 when a cmdlet fails and stops the chain."""
    command = 'git status && Get-Item ./missing && git push backup main'
    calls = _claude_turn_with_failures(accounts, gateway, [command], set(), tool='PowerShell')
    assert 'pushed_repo' not in calls[command], json.dumps(calls[command], indent=2)
