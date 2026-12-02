"""A line the agent reports exited 0 ran every step of its last && chain, so a push chained after another command
resolves; anything that line's exit does not prove stays as unknown as before. Checked on all five Python hooks."""
import unittest

from tests import test_account_resolution as base
from tests.test_account_resolution import HOOK_PATHS, HOOKS

PUSH = {'accounts': [{'platform': 'git', 'email': 'jdoe@gmail.com', 'source': 'command'}],
        'pushed_repo': 'jdoe-dev/app', 'pushed_remote': 'personal'}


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


class FolderKeptTests(unittest.TestCase):
    """After a failed command, the next call starts in the same folder only when nothing in it could change folder."""

    def test_a_command_that_names_no_folder_change_keeps_the_folder(self):
        for command in ('npm test', 'pytest -q && git status', 'grep -r foo . | head', 'git add . && git commit -m x'):
            for path, hook in zip(HOOK_PATHS, HOOKS):
                self.assertTrue(hook._account_folder_kept(command), '%s / %r' % (path, command))

    def test_a_command_that_may_change_folder_does_not(self):
        for command in ('cd sub && npm test', 'pushd sub', 'npm test; popd', 'source env.sh && make',
                        '. ./env.sh', 'eval "$SETUP"', 'f() { cd x; }; f', 'Set-Location sub; npm test',
                        'if true; then cd sub; fi', 'unbalanced "quote'):
            for path, hook in zip(HOOK_PATHS, HOOKS):
                self.assertFalse(hook._account_folder_kept(command), '%s / %r' % (path, command))


if __name__ == '__main__':
    unittest.main()
