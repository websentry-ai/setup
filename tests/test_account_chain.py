"""A line the agent reports exited 0 ran every step of its last && chain, so a push chained after another command
resolves; anything that line's exit does not prove stays as unknown as before. Checked on all five Python hooks."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tests import test_account_resolution as base
from tests.test_account_resolution import HOOK_PATHS, HOOKS

# A push names where it went and no account: the committer email is never sent.
PUSH = {'accounts': None, 'pushed_repo': 'jdoe-dev/app', 'pushed_remote': 'personal'}


class ChainedPushTests(unittest.TestCase):
    # The fake git and gh the account tests run against, without collecting those tests a second time here.
    setUp = base.AccountResolutionTests.setUp

    def each(self, command, succeeded=True):
        return [(path, hook._accounts(command, self.repo, {}, succeeded=succeeded))
                for path, hook in zip(HOOK_PATHS, HOOKS)]

    def assert_pushed(self, command):
        for path, resolved in self.each(command):
            self.assertEqual({k: (resolved or {}).get(k) for k in PUSH}, PUSH, '%s / %r' % (path, command))

    def assert_not_pushed(self, command, succeeded=True):
        for path, resolved in self.each(command, succeeded):
            self.assertNotIn('pushed_repo', resolved or {}, '%s / %r' % (path, command))

    # -- a line that exited 0 ran its whole last && chain ----------------------------------------------------------

    def test_a_push_after_another_command_resolves(self):
        self.assert_pushed('git status && git push personal main')

    def test_the_commit_and_push_line_agents_write_resolves(self):
        self.assert_pushed('git add -A && git commit -m "$(cat <<\'EOF\'\nship it\n\nCo-Authored-By: x\nEOF\n)" '
                           '&& git push personal main')

    def test_a_piped_push_at_the_end_of_a_chain_resolves(self):
        self.assert_pushed('git fetch && git push personal main 2>&1 | tail -5')

    def test_a_chain_after_a_semicolon_resolves(self):
        """`a; b && push` exits 0 only when the push ran; `a` always runs and says nothing either way."""
        self.assert_pushed('echo start; git status && git push personal main')

    def test_a_chain_after_a_brace_group_resolves(self):
        self.assert_pushed('{ git status; git log -1; } && git push personal main')

    def test_a_chain_after_a_subshell_resolves(self):
        self.assert_pushed('(cd sub && git status) && git push personal main')

    # -- what the exit does not prove stays unknown --------------------------------------------------------------

    def test_a_push_before_an_or_stays_unknown(self):
        """`push || true` exits 0 whether or not the push ran."""
        self.assert_not_pushed('git status && git push personal main || true')

    def test_a_push_before_a_semicolon_stays_unknown(self):
        """Only the last list's status is the line's: `push; echo done` exits 0 even if the push never ran."""
        self.assert_not_pushed('git status && git push personal main; echo done')

    def test_a_push_inside_an_if_stays_unknown(self):
        self.assert_not_pushed('if git diff --quiet; then git push personal main; fi')

    def test_a_backgrounded_line_stays_unknown(self):
        self.assert_not_pushed('git status && git push personal main &')

    def test_a_line_that_failed_or_was_not_reported_stays_unknown(self):
        self.assert_not_pushed('git status && git push personal main', succeeded=False)

    def test_a_step_that_can_end_the_shell_with_0_leaves_the_push_unknown(self):
        """`exit 0`, `exec`, a sourced script, eval, a function or an EXIT trap can end the line with 0 before the push."""
        for command in ('git status && exit 0 && git push personal main',
                        'source ./setup.sh && git push personal main', '. ./setup.sh && git push personal main',
                        'eval "$STEP" && git push personal main', 'f() { exit 0; }; f && git push personal main',
                        "trap 'exit 0' EXIT; git status && git push personal main",
                        "if true; then trap 'exit 0' EXIT; fi; git status && git push personal main",
                        'function TRAPEXIT { exit 0; }; git status && git push personal main',
                        'source ./env.sh; git status && git push personal main',
                        'if test -f x; then . ./x.sh; fi && git push personal main',
                        'exec true; git status && git push personal main',
                        'git status && bye && git push personal main',
                        '{ function f { exit 0; }; }; f && git push personal main',
                        'x=1 function f { exit 0; }; f && git push personal main',
                        'X=exit; git status && $X 0 && git push personal main',
                        'git status && "$DONE" && git push personal main', '$(echo exit) 0 && git push personal main',
                        'X=xit; git status && e$X 0 && git push personal main',
                        'git status && command -p exit 0 && git push personal main',
                        "alias x='exit 0'\nx && git push personal main"):
            self.assert_not_pushed(command)

    def test_an_exit_with_a_non_zero_status_does_not_block_the_push(self):
        """`cd dir || exit 1` cannot end the line with 0, so the chain after it still resolves."""
        self.assert_pushed('cd . || exit 1\ngit status && git push personal main')

    def test_an_exit_with_a_non_ascii_digit_keeps_the_rest_of_the_call(self):
        """`²` passes str.isdigit but not int(); the call still resolves instead of losing everything."""
        for path, resolved in self.each('true || exit ²; git push personal main'):
            self.assertEqual((resolved or {}).get('pushed_repo'), 'jdoe-dev/app', path)

    def test_ordinary_steps_before_the_push_do_not_block_it(self):
        for command in ('[ -d .git ] && git status && git push personal main',
                        'npm test && ./scripts/check.sh && python3 -m pytest -q && git push personal main',
                        'LC_ALL=C git status && env FOO=1 git log -1 && git push personal main'):
            self.assert_pushed(command)

    def test_a_negated_chain_stays_unknown(self):
        self.assert_not_pushed('git status && ! git push personal main')

    def test_a_call_that_may_not_have_run_still_resolves_nothing(self):
        for path, hook in zip(HOOK_PATHS, HOOKS):
            resolved = hook._accounts('git status && git push personal main', self.repo, {}, sure=False,
                                      succeeded=True)
            self.assertIsNone(resolved, path)

    def test_a_single_push_is_unchanged_either_way(self):
        for succeeded in (True, False):
            for path, resolved in self.each('git push personal main', succeeded):
                self.assertEqual({k: (resolved or {}).get(k) for k in PUSH}, PUSH, path)


class ExitSignalTests(unittest.TestCase):
    """Each agent's sign that a line exited 0; anything short of its own exit 0 reads as not succeeded."""
    setUp = base.AccountResolutionTests.setUp

    def test_codex_reads_only_its_own_header(self):
        codex = HOOKS[HOOK_PATHS.index('codex/hooks/unbound.py')]
        ok = 'Chunk ID: 1\nWall time: 0.1 seconds\nProcess exited with code 0\nOutput:\nok\n'
        self.assertTrue(codex._codex_exited_zero(ok))
        self.assertFalse(codex._codex_exited_zero(ok.replace('code 0', 'code 1')))
        # The command printed an exit-0 line of its own; Codex's header says it failed.
        self.assertFalse(codex._codex_exited_zero(
            'Process exited with code 1\nOutput:\nProcess exited with code 0\n'))
        self.assertFalse(codex._codex_exited_zero('no header at all'))
        # No header delimiter, so the whole text may be the command's own output.
        self.assertFalse(codex._codex_exited_zero('Process exited with code 0\n'))

    def test_codex_does_not_read_a_list_cmd_as_one_chain(self):
        """A list cmd is joined with spaces, so `bash -lc "cd sub && git push"` would read as an outer chain."""
        codex = HOOKS[HOOK_PATHS.index('codex/hooks/unbound.py')]
        for cmd, expected in (('git status && git push personal main', True),
                              (['bash', '-lc', 'git status && git push personal main'], False)):
            with self.subTest(cmd=cmd), tempfile.TemporaryDirectory() as tmp:
                rollout = os.path.join(tmp, 'rollout.jsonl')
                with open(rollout, 'w') as handle:
                    for payload in ({'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'go'}]},
                                    {'type': 'function_call', 'name': 'exec_command', 'call_id': 'c1',
                                     'arguments': json.dumps({'cmd': cmd})},
                                    {'type': 'function_call_output', 'call_id': 'c1',
                                     'output': 'Process exited with code 0\nOutput:\n'}):
                        handle.write(json.dumps({'timestamp': '2026-12-02T10:00:00.000Z', 'type': 'response_item',
                                                 'payload': payload}) + '\n')
                tools = codex.parse_codex_transcript_for_tools(rollout, session_cwd=self.repo)
                self.assertEqual('jdoe-dev/app' in json.dumps(tools), expected, json.dumps(tools)[:400])

    def test_codex_and_augment_on_windows_are_not_read_as_exited_0(self):
        """Their Windows shell is PowerShell, whose exit for a chain that stopped part-way is not confirmed."""
        codex = HOOKS[HOOK_PATHS.index('codex/hooks/unbound.py')]
        augment = HOOKS[HOOK_PATHS.index('augment/hooks/unbound.py')]
        with patch.object(codex.os, 'name', 'nt'):
            self.assertFalse(codex._codex_exited_zero('Process exited with code 0\nOutput:\nok\n'))
        with patch.object(augment.os, 'name', 'nt'):
            self.assertFalse(augment._augment_exited_zero({'tool_output': '<return-code>0</return-code>\n<output>\n</output>'}))

    def test_copilot_needs_its_own_exit_0_at_the_end(self):
        copilot = HOOKS[HOOK_PATHS.index('copilot/hooks/unbound.py')]
        self.assertTrue(copilot._copilot_exited_zero('done\n<exited with exit code 0>\n'))
        self.assertFalse(copilot._copilot_exited_zero('done\n<exited with exit code 1>'))
        # An async or still-running call returns before any exit.
        self.assertFalse(copilot._copilot_exited_zero('started in the background'))
        self.assertFalse(copilot._copilot_exited_zero('<exited with exit code 0>\nmore output after it'))
        # Since 1.0.60 a finished call ends with its shell's id instead.
        self.assertTrue(copilot._copilot_exited_zero('main -> main\n<shellId: 0 completed with exit code 0>'))
        self.assertFalse(copilot._copilot_exited_zero('main -> main\n<shellId: 0 completed with exit code 128>'))
        self.assertFalse(copilot._copilot_exited_zero('<command started in background with shellId: 3>'))
        self.assertFalse(copilot._copilot_exited_zero('<shellId: 0 completed with exit code 0>\nmore output after it'))

    def test_copilot_does_not_read_a_powershell_exit_0_as_the_chain_running(self):
        copilot = HOOKS[HOOK_PATHS.index('copilot/hooks/unbound.py')]
        command = 'git status && git push personal main'
        for tool, expected in (('bash', True), ('powershell', False)):
            with self.subTest(tool=tool):
                mapped = copilot.map_copilot_tool(tool, {'command': command}, 'ok\n<exited with exit code 0>',
                                                  shell_state={'dir': self.repo}, root_projects={})
                self.assertEqual('jdoe-dev/app' in json.dumps(mapped), expected, json.dumps(mapped)[:300])

    def test_augment_needs_a_reported_return_code_of_0(self):
        augment = HOOKS[HOOK_PATHS.index('augment/hooks/unbound.py')]
        self.assertTrue(augment._augment_exited_zero(
            {'tool_output': '<return-code>\n0\n</return-code>\n<output>\n\n</output>'}))
        self.assertFalse(augment._augment_exited_zero({'tool_output': '<return-code>\n1\n</return-code>'}))
        # wait: false, or past max_wait_seconds: no error and no return code.
        self.assertFalse(augment._augment_exited_zero({'tool_output': 'Process launched with terminal ID 4'}))
        self.assertFalse(augment._augment_exited_zero(
            {'tool_error': 'denied', 'tool_output': '<return-code>\n0\n</return-code>'}))
        # Returned while still running, and the command's own output happens to print a return code of 0.
        self.assertFalse(augment._augment_exited_zero(
            {'tool_output': 'Still running.\n<output>\n<return-code>0</return-code>\n</output>'}))
        # No <output> delimiter, or a later code after a non-zero one: only Augment's own first code counts.
        self.assertFalse(augment._augment_exited_zero({'tool_output': 'Still running.\n<return-code>0</return-code>'}))
        self.assertFalse(augment._augment_exited_zero(
            {'tool_output': '<return-code>1</return-code>\nx <return-code>0</return-code>\n<output>\n</output>'}))

    def test_claude_code_does_not_trust_a_line_ending_in_a_search(self):
        claude = HOOKS[HOOK_PATHS.index('claude-code/hooks/unbound.py')]
        for command in ('git commit -m x && git push 2>&1 | grep -i error', 'git push && test -f done',
                        'git push && rg TODO', 'git push && diff a b', 'unbalanced "quote',
                        'git push 2>&1 | GREP_COLOR=1 grep error', 'git push | LC_ALL=C grep -i error',
                        'git push && env grep x f'):
            self.assertTrue(claude._claude_exit_reinterpreted(command), command)
        for command in ('git commit -m x && git push', 'git push 2>&1 | tail -5', 'git push; echo grep'):
            self.assertFalse(claude._claude_exit_reinterpreted(command), command)


if __name__ == '__main__':
    unittest.main()
