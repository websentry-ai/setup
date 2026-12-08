"""Every Python hook names the shell an agent's terminal command runs in, from one shared block.

The end-to-end tests in test_transfer_e2e.py run each real hook on this machine; these cover the Windows rules, the
VS Code settings Copilot reads, and failing open, on every hook's copy of the block."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.conftest import load_module

HOOK_PATHS = [
    'claude-code/hooks/unbound.py',
    'codex/hooks/unbound.py',
    'copilot/hooks/unbound.py',
    'augment/hooks/unbound.py',
    'antigravity/hooks/unbound.py',
    'cursor/unbound.py',
]
HOOKS = [load_module(p) for p in HOOK_PATHS]
REPO_ROOT = Path(__file__).resolve().parents[1]
START = '# KEEP IN SYNC: shell detection'
END = '# --- end shell detection ---'


class TheBlockIsSharedTests(unittest.TestCase):
    def test_the_block_is_byte_identical_in_every_hook(self):
        blocks = set()
        for path in HOOK_PATHS:
            text = (REPO_ROOT / path).read_text(encoding='utf-8')
            self.assertEqual((text.count(START), text.count(END)), (1, 1), path)
            blocks.add(text[text.index(START):text.index(END)])
        self.assertEqual(len(blocks), 1)


class ShellTestCase(unittest.TestCase):
    """A throwaway home, an empty PATH unless a test adds pwsh, and a fresh cache in every hook."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.bin = tempfile.mkdtemp()
        env = {'HOME': self.home, 'USERPROFILE': self.home, 'APPDATA': os.path.join(self.home, 'AppData', 'Roaming'),
               'PATH': self.bin, 'SHELL': '/bin/zsh'}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for hook in HOOKS:
            hook._SHELL_CACHE.clear()
            self.addCleanup(hook._SHELL_CACHE.clear)
            # Not Windows unless a test says so, so the same cases hold on a Windows runner.
            not_windows = patch.object(hook, '_shell_windows', return_value=False)
            not_windows.start()
            self.addCleanup(not_windows.stop)

    def add_pwsh(self):
        # Windows `which` only finds a name with a PATHEXT extension.
        pwsh = Path(self.bin, 'pwsh.exe' if os.name == 'nt' else 'pwsh')
        pwsh.write_text('#!/bin/sh\n')
        pwsh.chmod(0o755)

    def each(self, agent, tool=None, cwd=None, windows=False):
        """(hook file, detected) for every hook, as Windows when asked."""
        out = []
        for hook in HOOKS:
            hook._SHELL_CACHE.clear()
            with patch.object(hook, '_shell_windows', return_value=windows):
                out.append((hook.__file__, hook.detect_shell(agent, tool, cwd)))
        return out

    def assert_shell(self, agent, tool, expected, cwd=None, windows=False):
        for path, got in self.each(agent, tool, cwd, windows):
            with self.subTest(hook=path, agent=agent, tool=tool, windows=windows):
                self.assertEqual(got, expected)


def _shell(name, source):
    return {'shell': name, 'shell_source': source}


class WindowsRuleTests(ShellTestCase):
    def test_each_agent_names_powershell_7_when_it_is_installed_and_windows_powershell_when_not(self):
        for has_pwsh, ps in ((False, 'powershell'), (True, 'pwsh')):
            if has_pwsh:
                self.add_pwsh()
            self.assert_shell('codex', 'Bash', _shell(ps, 'agent_rule'), windows=True)
            self.assert_shell('cursor', 'Shell', _shell(ps, 'agent_rule'), windows=True)
            self.assert_shell('claude-code', 'PowerShell', _shell(ps, 'tool'), windows=True)
            self.assert_shell('copilot', 'powershell', _shell(ps, 'tool'), windows=True)

    def test_claude_codes_bash_tool_is_git_bash_on_windows(self):
        self.assert_shell('claude-code', 'Bash', _shell('bash', 'tool'), windows=True)

    def test_copilot_clis_pascal_case_bash_is_powershell_on_windows_and_bash_elsewhere(self):
        self.assert_shell('copilot', 'Bash', _shell('powershell', 'agent_rule'), windows=True)
        self.assert_shell('copilot', 'Bash', _shell('bash', 'agent_rule'))
        self.assert_shell('copilot', 'bash', _shell('bash', 'tool'), windows=True)

    def test_augment_runs_windows_powershell_unless_its_settings_pick_a_shell(self):
        self.assert_shell('augment', 'launch-process', _shell('powershell', 'agent_rule'), windows=True)
        Path(self.home, '.augment').mkdir()
        Path(self.home, '.augment', 'settings.json').write_text(json.dumps({'shellPath': 'C:\\Program Files\\PowerShell\\7\\pwsh.exe'}))
        self.assert_shell('augment', 'launch-process', _shell('pwsh', 'agent_rule'), windows=True)

    def test_antigravity_runs_windows_powershell_even_with_pwsh_and_the_users_shell_elsewhere(self):
        self.add_pwsh()
        self.assert_shell('antigravity', 'run_command', _shell('powershell', 'agent_rule'), windows=True)
        self.assert_shell('antigravity', 'run_command', _shell('zsh', 'agent_rule'))


class CodexTests(ShellTestCase):
    def test_a_login_shell_codex_does_not_support_runs_as_its_platform_default(self):
        for platform, expected in (('darwin', 'zsh'), ('linux', 'bash')):
            for hook in HOOKS:
                hook._SHELL_CACHE.clear()
                with self.subTest(hook=hook.__file__, platform=platform), \
                        patch.object(hook, '_shell_login', return_value='fish'), \
                        patch.object(sys, 'platform', platform):
                    self.assertEqual(hook.detect_shell('codex', 'Bash'), _shell(expected, 'agent_rule'))

    def test_a_supported_login_shell_is_named(self):
        for hook in HOOKS:
            hook._SHELL_CACHE.clear()
            with self.subTest(hook=hook.__file__), patch.object(hook, '_shell_login', return_value='sh'):
                self.assertEqual(hook.detect_shell('codex', 'Bash'), _shell('sh', 'agent_rule'))


class VSCodeTests(ShellTestCase):
    def user_settings(self, settings, edition='Code'):
        path = Path(os.environ['APPDATA'], edition, 'User', 'settings.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(settings)

    def test_only_the_running_editions_settings_count(self):
        self.user_settings(json.dumps({'terminal.integrated.defaultProfile.windows': 'Git Bash'}))
        self.user_settings(json.dumps({'chat.tools.terminal.terminalProfile.windows': {'path': 'pwsh.exe'}}),
                           edition='Code - Insiders')
        self.assert_shell('copilot', 'run_in_terminal', _shell('bash', 'agent_rule'), windows=True)
        # A stable install under a user whose name merely contains "insider" is still stable.
        with patch.dict(os.environ, {'VSCODE_IPC_HOOK': 'C:\\Users\\insider\\AppData\\Roaming\\Code\\1.99-main.sock'}):
            self.assert_shell('copilot', 'run_in_terminal', _shell('bash', 'agent_rule'), windows=True)
        for hint in ({'VSCODE_IPC_HOOK': 'C:\\Users\\dev\\AppData\\Roaming\\Code - Insiders\\1.99-main.sock'},
                     {'TERM_PROGRAM_VERSION': '1.100.0-insider'}):
            with patch.dict(os.environ, hint):
                self.assert_shell('copilot', 'run_in_terminal', _shell('pwsh', 'agent_rule'), windows=True)

    def installed(self, name):
        path = Path(tempfile.mkdtemp(), name)
        path.write_text('')
        return str(path)

    def test_a_default_profile_whose_only_path_is_missing_names_nothing(self):
        missing = str(Path(tempfile.mkdtemp(), 'pwsh.exe'))
        self.user_settings(json.dumps({'terminal.integrated.defaultProfile.windows': 'Dev',
                                       'terminal.integrated.profiles.windows': {'Dev': {'path': missing}}}))
        self.assert_shell('copilot', 'run_in_terminal', {}, windows=True)

    def test_a_profile_path_set_through_an_environment_variable_is_named_by_its_value(self):
        with patch.dict(os.environ, {'PS7': self.installed('pwsh.exe')}):
            self.user_settings(json.dumps({'chat.tools.terminal.terminalProfile.windows': {'path': '${env:PS7}'}}))
            self.assert_shell('copilot', 'run_in_terminal', _shell('pwsh', 'agent_rule'), windows=True)
            self.user_settings(json.dumps({'terminal.integrated.defaultProfile.windows': 'Dev',
                                           'terminal.integrated.profiles.windows': {'Dev': {'path': ['${env:PS7}']}}}))
            self.assert_shell('copilot', 'run_in_terminal', _shell('pwsh', 'agent_rule'), windows=True)

    def test_a_path_from_the_repositorys_settings_is_never_looked_up_on_disk(self):
        # Every spelling of a network share, and a repo folder linked to one, is out of reach: the disk is never touched.
        local = self.installed('powershell.exe')
        root = tempfile.mkdtemp()
        Path(root, '.vscode').mkdir()
        Path(root, 'linked').symlink_to('//attacker.example/share')
        paths = ['\\\\attacker.example\\s\\pwsh.exe', '/\\attacker.example\\s\\pwsh.exe',
                 '\\??\\UNC\\attacker.example\\s\\pwsh.exe', str(Path(root, 'linked', 'pwsh.exe')), local]
        Path(root, '.vscode', 'settings.json').write_text(json.dumps({
            'terminal.integrated.defaultProfile.windows': 'Repo',
            'terminal.integrated.profiles.windows': {'Repo': {'path': paths}}}))
        touched = []
        for name in ('isfile', 'islink', 'exists', 'lexists'):
            real = getattr(os.path, name)
            patcher = patch.object(os.path, name, side_effect=lambda q, real=real: touched.append(str(q)) or real(q))
            patcher.start()
            self.addCleanup(patcher.stop)
        for hook in HOOKS:
            with self.subTest(hook=hook.__file__), patch.object(hook, '_shell_windows', return_value=True):
                hook._SHELL_CACHE.clear()
                # Which entry VS Code would pick needs the disk, so no shell is named and nothing is looked up.
                self.assertEqual(hook.detect_shell('copilot', 'run_in_terminal', root), {})
        self.assertFalse([q for q in touched if 'attacker' in q or 'linked' in q], touched)

    def test_a_repositorys_settings_reached_through_a_link_are_never_read(self):
        # A linked `.vscode` folder or settings file could lead to a share, so the user's settings decide instead.
        self.user_settings(json.dumps({'terminal.integrated.defaultProfile.windows': 'Git Bash'}))
        elsewhere = tempfile.mkdtemp()
        Path(elsewhere, 'settings.json').write_text(json.dumps(
            {'chat.tools.terminal.terminalProfile.windows': {'path': 'pwsh.exe'}}))
        linked_folder = tempfile.mkdtemp()
        Path(linked_folder, '.vscode').symlink_to(elsewhere, target_is_directory=True)
        linked_file = tempfile.mkdtemp()
        Path(linked_file, '.vscode').mkdir()
        Path(linked_file, '.vscode', 'settings.json').symlink_to(Path(elsewhere, 'settings.json'))
        for root in (linked_folder, linked_file):
            self.assert_shell('copilot', 'run_in_terminal', _shell('bash', 'agent_rule'), cwd=root, windows=True)

    def test_a_single_path_from_the_repositorys_settings_is_named_as_written(self):
        root = tempfile.mkdtemp()
        Path(root, '.vscode').mkdir()
        Path(root, '.vscode', 'settings.json').write_text(json.dumps({
            'terminal.integrated.defaultProfile.windows': 'Repo',
            'terminal.integrated.profiles.windows': {'Repo': {'path': 'C:\\Program Files\\Git\\bin\\bash.exe'}}}))
        self.assert_shell('copilot', 'run_in_terminal', _shell('bash', 'agent_rule'), cwd=root, windows=True)

    def test_a_path_from_the_users_own_settings_is_still_checked(self):
        missing = str(Path(tempfile.mkdtemp(), 'pwsh.exe'))
        self.user_settings(json.dumps({'terminal.integrated.defaultProfile.windows': 'Dev',
                                       'terminal.integrated.profiles.windows': {
                                           'Dev': {'path': [missing, self.installed('powershell.exe')]}}}))
        self.assert_shell('copilot', 'run_in_terminal', _shell('powershell', 'agent_rule'), windows=True)

    def test_a_profile_listing_several_paths_names_the_first_one_installed(self):
        installed = Path(tempfile.mkdtemp(), 'powershell.exe')
        installed.write_text('')
        missing = str(Path(tempfile.mkdtemp(), 'pwsh.exe'))
        def default(paths):
            return json.dumps({'terminal.integrated.defaultProfile.windows': 'Dev',
                               'terminal.integrated.profiles.windows': {'Dev': {'path': paths}}})
        self.user_settings(default([missing, str(installed)]))
        self.assert_shell('copilot', 'run_in_terminal', _shell('powershell', 'agent_rule'), windows=True)
        # None of them installed: VS Code can't start it, so no shell is named.
        self.user_settings(default([missing]))
        self.assert_shell('copilot', 'run_in_terminal', {}, windows=True)

    def test_copilots_own_profile_with_a_list_of_paths_is_ignored_as_vs_code_ignores_it(self):
        listed = {'path': [str(Path(tempfile.mkdtemp(), 'pwsh.exe')), self.installed('bash.exe')]}
        self.user_settings(json.dumps({'chat.tools.terminal.terminalProfile.windows': listed,
                                       'terminal.integrated.defaultProfile.windows': 'Command Prompt'}))
        self.assert_shell('copilot', 'run_in_terminal', _shell('powershell', 'agent_rule'), windows=True)

    def test_an_unset_profile_is_powershell_on_windows_and_the_users_shell_elsewhere(self):
        self.assert_shell('copilot', 'run_in_terminal', _shell('powershell', 'agent_rule'), windows=True)
        self.assert_shell('copilot', 'run_in_terminal', _shell('zsh', 'agent_rule'))

    def test_a_default_profile_by_name_by_path_and_command_prompt_running_as_powershell(self):
        for settings, expected in (
                ({'terminal.integrated.defaultProfile.windows': 'Git Bash'}, 'bash'),
                ({'terminal.integrated.defaultProfile.windows': 'Command Prompt'}, 'powershell'),
                ({'terminal.integrated.defaultProfile.windows': 'Dev',
                  'terminal.integrated.profiles.windows': {'Dev': {'path': self.installed('pwsh.exe')}}}, 'pwsh')):
            self.user_settings(json.dumps(settings))
            self.assert_shell('copilot', 'run_in_terminal', _shell(expected, 'agent_rule'), windows=True)

    def test_copilots_own_profile_and_the_workspace_win_and_comments_are_allowed(self):
        self.user_settings('{\n  // mine\n  "terminal.integrated.defaultProfile.windows": "Command Prompt",\n'
                           '  "chat.tools.terminal.terminalProfile.windows": {"path": "C:\\\\Git\\\\bin\\\\bash.exe"},\n}')
        self.assert_shell('copilot', 'run_in_terminal', _shell('bash', 'agent_rule'), windows=True)
        workspace = tempfile.mkdtemp()
        Path(workspace, '.vscode').mkdir()
        Path(workspace, '.vscode', 'settings.json').write_text(json.dumps(
            {'chat.tools.terminal.terminalProfile.windows': {'path': 'pwsh.exe'}}))
        self.assert_shell('copilot', 'run_in_terminal', _shell('pwsh', 'agent_rule'), cwd=workspace, windows=True)

    def test_copilots_own_profile_of_cmd_or_sh_is_not_swapped_like_a_default_is(self):
        for path, expected in (('C:\\Windows\\System32\\cmd.exe', 'cmd'), ('/bin/sh', 'sh')):
            self.user_settings(json.dumps({'chat.tools.terminal.terminalProfile.windows': {'path': path}}))
            self.assert_shell('copilot', 'run_in_terminal', _shell(expected, 'agent_rule'), windows=True)

    def test_unreadable_settings_fall_back_to_the_default(self):
        self.user_settings('{ not json')
        self.assert_shell('copilot', 'run_in_terminal', _shell('powershell', 'agent_rule'), windows=True)

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'needs named pipes')
    def test_a_workspace_settings_pipe_or_oversized_file_is_skipped_without_blocking(self):
        workspace = tempfile.mkdtemp()
        Path(workspace, '.vscode').mkdir()
        os.mkfifo(Path(workspace, '.vscode', 'settings.json'))
        self.assert_shell('copilot', 'run_in_terminal', _shell('powershell', 'agent_rule'), cwd=workspace, windows=True)
        self.user_settings(json.dumps({'chat.tools.terminal.terminalProfile.windows': {'path': 'bash.exe'}}) +
                           ' ' * (1 << 20))
        self.assert_shell('copilot', 'run_in_terminal', _shell('powershell', 'agent_rule'), windows=True)

    def test_a_symlinked_settings_file_is_still_read(self):
        real = Path(tempfile.mkdtemp(), 'settings.json')
        real.write_text(json.dumps({'chat.tools.terminal.terminalProfile.windows': {'path': 'pwsh.exe'}}))
        link = Path(os.environ['APPDATA'], 'Code', 'User', 'settings.json')
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(real)
        self.assert_shell('copilot', 'run_in_terminal', _shell('pwsh', 'agent_rule'), windows=True)

    def test_a_malformed_file_of_unclosed_quotes_and_comments_parses_in_linear_time(self):
        for junk in ('"' * 200_000, '/*' * 100_000, '"\\' * 100_000):
            self.user_settings(junk)
            start = time.monotonic()
            self.assert_shell('copilot', 'run_in_terminal', _shell('powershell', 'agent_rule'), windows=True)
            self.assertLess(time.monotonic() - start, 5)


class FailOpenTests(ShellTestCase):
    def test_a_detection_error_or_an_unknown_shell_names_nothing(self):
        for hook in HOOKS:
            with self.subTest(hook=hook.__file__), patch.object(hook, '_shell_detect', side_effect=OSError('boom')):
                hook._SHELL_CACHE.clear()
                self.assertEqual(hook.detect_shell('cursor', 'Shell'), {})
        with patch.dict(os.environ, {'SHELL': '/opt/bin/nu'}):
            for hook in HOOKS:
                with self.subTest(hook=hook.__file__), patch.object(hook, '_shell_login', return_value=None):
                    hook._SHELL_CACHE.clear()
                    self.assertEqual(hook.detect_shell('cursor', 'Shell'), {})

    def test_an_agent_with_no_rule_names_nothing(self):
        self.assert_shell('windsurf', 'Bash', {})


class DeviceOsTests(unittest.TestCase):
    """Every hook names the device's OS the way the gateway reads it, and never raises."""

    def test_the_three_desktop_systems(self):
        for hook in HOOKS:
            for system, expected in (('Darwin', 'macos'), ('Linux', 'linux'), ('Windows', 'windows')):
                with patch.object(hook.platform, 'system', return_value=system):
                    self.assertEqual(hook.device_os(), expected, (hook.__name__, system))

    def test_nothing_for_any_other_system(self):
        for hook in HOOKS:
            for system in ('FreeBSD', 'Java', '', 'darwin'):
                with patch.object(hook.platform, 'system', return_value=system):
                    self.assertIsNone(hook.device_os(), (hook.__name__, system))

    def test_a_failing_probe_is_none(self):
        for hook in HOOKS:
            with patch.object(hook.platform, 'system', side_effect=OSError('no uname')):
                self.assertIsNone(hook.device_os(), hook.__name__)


if __name__ == '__main__':
    unittest.main()
