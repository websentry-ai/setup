"""Every shipped hook, run as its editor runs it against a recording server, sends the checkout's Git site beside a
repository name that stays a bare owner/repo, and a broken ssh config costs only the site."""

import os
import subprocess
import sys

import pytest

from tests.antigravity.hooks.test_antigravity_hooks import HookRun, payload, tool_call
from tests.test_transfer_e2e import (  # noqa: F401  (gateway and sandbox are fixtures)
    RUNS, gateway, hook_env, sandbox, tool_entries, turn_log,
)

TOOLS = sorted(set(RUNS) - {'pi'})
WINDOWS = sys.platform == 'win32'


def env_for(sandbox, gateway):
    """The harness's hook environment, with this system's own PATH and home variables so it runs on any OS."""
    env = hook_env(sandbox, gateway)
    env['PATH'] = os.pathsep.join([str(sandbox['bin']), os.environ.get('PATH', '')])
    if WINDOWS:
        env.update(USERPROFILE=str(sandbox['home']), SYSTEMROOT=os.environ.get('SYSTEMROOT', r'C:\Windows'))
    return env
FIELDS = ('project', 'git_branch', 'git_host')


def checkout(project, origin):
    for args in (['init', '-q', '-b', 'feature/x'], ['remote', 'add', 'origin', origin]):
        subprocess.run(['git', *args], cwd=str(project), check=True, capture_output=True)


def sent(body):
    """The repository fields on the turn and on each of its calls."""
    return [{key: part.get(key) for key in FIELDS} for part in [body, *tool_entries(body)]]


@pytest.mark.parametrize('tool', TOOLS)
def test_a_gitlab_checkout_sends_its_site_beside_the_bare_repository(tool, sandbox, gateway):
    checkout(sandbox['project'], 'https://gitlab.com/acme/api.git')
    RUNS[tool](sandbox, env_for(sandbox, gateway))
    parts = sent(turn_log(gateway, tool))
    assert len(parts) >= 2
    assert all(part == {'project': 'acme/api', 'git_branch': 'feature/x', 'git_host': 'gitlab.com'} for part in parts)


@pytest.mark.parametrize('tool', TOOLS)
def test_an_ssh_shortcut_to_github_sends_github(tool, sandbox, gateway):
    (sandbox['home'] / '.ssh' / 'config').write_text('Host gh-work\n  HostName github.com\n')
    checkout(sandbox['project'], 'git@gh-work:acme/api.git')
    RUNS[tool](sandbox, env_for(sandbox, gateway))
    parts = sent(turn_log(gateway, tool))
    assert len(parts) >= 2
    assert all(part == {'project': 'acme/api', 'git_branch': 'feature/x', 'git_host': 'github.com'} for part in parts)


@pytest.mark.parametrize('tool', TOOLS)
def test_a_broken_ssh_config_still_sends_the_repository_and_branch(tool, sandbox, gateway):
    (sandbox['home'] / '.ssh' / 'config').write_text('Include /x\0y/*\nHost gl\n  HostName gitlab.com\n')
    checkout(sandbox['project'], 'git@gl:acme/api.git')
    RUNS[tool](sandbox, env_for(sandbox, gateway))
    parts = sent(turn_log(gateway, tool))
    assert len(parts) >= 2
    assert all(part == {'project': 'acme/api', 'git_branch': 'feature/x', 'git_host': 'gl'} for part in parts)


@pytest.mark.skipif(WINDOWS, reason='the Antigravity harness records requests through a POSIX fake curl')
class AntigravityGitHostTests(HookRun):
    def turn(self, origin, ssh_config=None):
        repo = self.root / 'repo'
        repo.mkdir()
        checkout(repo, origin)
        if ssh_config is not None:
            (self.home / '.ssh').mkdir()
            (self.home / '.ssh' / 'config').write_text(ssh_config)
        where = {'cwd': str(repo), 'workspacePaths': [str(repo)]}
        self.run_hook(payload('PostToolUse', error='', **where, **tool_call(
            'run_command', {'CommandLine': 'ls', 'Cwd': str(repo)}, call_id='call_1')))
        self.run_hook(payload('Stop', **where))
        [turn] = self.requests('/v1/hooks/antigravity')
        return sent(turn)

    def test_a_gitlab_checkout_sends_its_site_beside_the_bare_repository(self):
        parts = self.turn('https://gitlab.com/acme/api.git')
        self.assertTrue(any(part['git_host'] for part in parts), parts)
        for part in parts:
            if part['project']:
                self.assertEqual(part, {'project': 'acme/api', 'git_branch': 'feature/x', 'git_host': 'gitlab.com'})

    def test_a_broken_ssh_config_still_sends_the_repository_and_branch(self):
        parts = self.turn('git@gl:acme/api.git', 'Include /x\0y/*\nHost gl\n  HostName gitlab.com\n')
        self.assertTrue(any(part['project'] for part in parts), parts)
        for part in parts:
            if part['project']:
                self.assertEqual(part, {'project': 'acme/api', 'git_branch': 'feature/x', 'git_host': 'gl'})
