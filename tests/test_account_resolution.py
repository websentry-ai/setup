"""Every hook records which account each git and gh call acted as, checked on all five Python hooks with fake
`git` and `gh` programs on PATH so the resolution runs for real and every command run is logged."""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.conftest import load_module
from tests.test_transfer_destination import FAKE_SSH, _entries

HOOK_PATHS = [
    'claude-code/hooks/unbound.py',
    'codex/hooks/unbound.py',
    'copilot/hooks/unbound.py',
    'augment/hooks/unbound.py',
    'cursor/unbound.py',
]
HOOKS = [load_module(p) for p in HOOK_PATHS]
START = '# KEEP IN SYNC: account resolution'
END = '# --- end account resolution ---'
# The digest of the shared account block, so a change to it is a deliberate one.
BLOCK_SHA256 = 'ba6c4c1319e1737c9dfd7a5753d95cbf1631aeb790cc987692403a7d79668d56'
# Not a real credential; it only has to sit where a token goes.
FAKE_TOKEN = 'gho_' + 'a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8'  # gitleaks:allow

# A `git` stand-in: answers `config --get` and `--get-regexp`, `remote get-url --push` and `symbolic-ref` from FAKE_GIT_ANSWERS,
# honours GIT_CONFIG_GLOBAL as git does, and logs every call.
FAKE_GIT = '''#!{python}
import json, os, re, sys
args = sys.argv[1:]
with open(os.environ['FAKE_RUN_LOG'], 'a') as log:
    log.write(json.dumps({{'argv': ['git'] + args, 'cwd': os.getcwd(),
                           'env': {{k: v for k, v in os.environ.items() if k.startswith('GIT_')}}}}) + '\\n')
answers = json.loads(os.environ.get('FAKE_GIT_ANSWERS') or '{{}}')
if args[:2] == ['config', '--get-regexp']:
    # Every gh-resolved key, and the repositoryformatversion every checkout holds; a null answer fails the lookup.
    marks = {{k: v for k, v in answers.items() if k.startswith('remote.') and k.endswith('.gh-resolved')}}
    if any(v is None for v in marks.values()):
        sys.exit(2)
    print('core.repositoryformatversion 0')
    for key, value in marks.items():
        print('%s %s' % (key, value))
    sys.exit(0)
if args[:2] == ['config', '--get']:
    # git's `--default=<value>`: printed, with exit 0, when the key is not set.
    default = next((a.split('=', 1)[1] for a in args[2:] if a.startswith('--default=')), None)
    args = [a for a in args if not a.startswith('--default=')]
    name = args[2]
    # Command-level configuration, as `git -c` hands it on, wins over every file.
    for key, value in re.findall(r"'([^']*)'='([^']*)'", os.environ.get('GIT_CONFIG_PARAMETERS', '')):
        if key == name:
            print(value)
            sys.exit(0)
    count = int(os.environ.get('GIT_CONFIG_COUNT') or 0)
    for n in range(count):
        if os.environ.get('GIT_CONFIG_KEY_%d' % n) == name:
            print(os.environ.get('GIT_CONFIG_VALUE_%d' % n, ''))
            sys.exit(0)
    # A global config file named in the environment wins, exactly as git's own precedence does.
    override = os.environ.get('GIT_CONFIG_GLOBAL')
    if override and os.path.exists(override):
        for line in open(override):
            if line.strip().startswith(name.split('.')[-1] + ' ='):
                print(line.split('=', 1)[1].strip())
                sys.exit(0)
    # And `$HOME/.gitconfig` after it, which is where git looks when no file is named.
    home = os.path.join(os.environ.get('HOME') or '', '.gitconfig')
    if os.path.exists(home):
        for line in open(home):
            if line.strip().startswith(name.split('.')[-1] + ' ='):
                print(line.split('=', 1)[1].strip())
                sys.exit(0)
    if name in answers and answers[name] is None:
        # A lookup that fails, as a corrupt or unreadable config does.
        sys.exit(2)
    if name in answers:
        print(answers[name])
        sys.exit(0)
    if default is not None:
        print(default)
        sys.exit(0)
    sys.exit(1)
if args[:2] == ['remote', '-v']:
    # The checkout's remotes, from FAKE_GIT_ANSWERS['remote.<name>.url'], listed by name as git does.
    for key in sorted(k for k in answers if k.startswith('remote.') and k.endswith('.url')):
        name = key[len('remote.'):-len('.url')]
        print('%s\t%s (fetch)' % (name, answers[key]))
        print('%s\t%s (push)' % (name, answers[key]))
    # A remote named through the indexed config, its push URL rewritten as git does: pushInsteadOf first, then
    # insteadOf. FAKE_GIT_ANSWERS['pushinsteadof'] / ['insteadof'] map the replacement base to the matched one.
    for n in range(int(os.environ.get('GIT_CONFIG_COUNT') or 0)):
        key = os.environ.get('GIT_CONFIG_KEY_%d' % n, '')
        if key.startswith('remote.') and key.endswith('.url'):
            name, url = key[len('remote.'):-len('.url')], os.environ.get('GIT_CONFIG_VALUE_%d' % n, '')
            pushed = url
            for table in ('pushinsteadof', 'insteadof'):
                hit = next(((w, h) for w, h in answers.get(table, {{}}).items() if url.startswith(h)), None)
                if hit:
                    pushed = hit[0] + url[len(hit[1]):]
                    break
            print('%s\t%s (fetch)' % (name, url))
            print('%s\t%s (push)' % (name, pushed))
    sys.exit(0)
if args[:3] == ['remote', 'get-url', '--push']:
    # Keyed by folder as well as remote, so a `-C` that is ignored answers for the wrong checkout. A list is a
    # remote with several push URLs, which `--all` prints one per line and the plain form prints the first of.
    url = answers.get('remote.' + args[-1] + '@' + os.getcwd(), answers.get('remote.' + args[-1]))
    if url is None:
        sys.exit(2)
    urls = url if isinstance(url, list) else [url]
    print('\\n'.join(urls if '--all' in args else urls[:1]))
    sys.exit(0)
if args[:1] == ['symbolic-ref']:
    branch = answers.get('branch')
    if branch is None:
        sys.exit(1)
    print(branch)
    sys.exit(0)
sys.exit(3)
'''

# A `gh` stand-in: answers `config get -h <host> user` from FAKE_GH_USERS and logs every call. Its config file holds
# an oauth_token, which nothing may ever read.
FAKE_GH = '''#!{python}
import json, os, sys
args = sys.argv[1:]
with open(os.environ['FAKE_RUN_LOG'], 'a') as log:
    log.write(json.dumps({{'argv': ['gh'] + args, 'cwd': os.getcwd()}}) + '\\n')
users = json.loads(os.environ.get('FAKE_GH_USERS') or '{{}}')
if args[:2] == ['config', 'get'] and '-h' in args:
    host = args[args.index('-h') + 1]
    # `host@folder` answers only from that folder, as a relative GH_CONFIG_DIR would.
    here = host + '@' + os.path.realpath(os.getcwd())
    if args[-1] == 'user' and (here in users or host in users):
        print(users.get(here, users.get(host)))
        sys.exit(0)
    sys.exit(1)
sys.exit(3)
'''


class AccountResolutionTests(unittest.TestCase):

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.repo = tempfile.mkdtemp()
        bin_dir = tempfile.mkdtemp()
        # gh's own config, with a token in it, so a test can prove nothing reads the file.
        config = Path(self.home, '.config', 'gh')
        config.mkdir(parents=True)
        Path(config, 'hosts.yml').write_text(
            'github.com:\n    user: file-only-login\n    oauth_token: %s\n' % FAKE_TOKEN)
        for name, source in (('git', FAKE_GIT), ('gh', FAKE_GH)):
            path = Path(bin_dir, name)
            path.write_text(source.format(python=sys.executable))
            path.chmod(0o755)
        self.run_log = os.path.join(bin_dir, 'runs.jsonl')
        Path(self.run_log).touch()
        env = {'PATH': bin_dir + os.pathsep + os.environ.get('PATH', ''), 'HOME': self.home,
               'FAKE_RUN_LOG': self.run_log,
               'FAKE_GIT_ANSWERS': json.dumps({'user.email': 'jdoe@gmail.com', 'branch': 'main',
                                               'remote.origin': 'https://github.com/acme/app.git',
                                               'remote.personal': 'git@github.com:jdoe-dev/app.git/'}),
               'FAKE_GH_USERS': json.dumps({'github.com': 'jdoe', 'github.acme.com': 'j.doe'})}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        # A token or host this machine's shell exports would change what is resolved; the dict patch puts it back.
        for key in [k for k in os.environ if k in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_HOST', 'GH_ENTERPRISE_TOKEN',
                                                   'GITHUB_ENTERPRISE_TOKEN', 'GIT_CONFIG_GLOBAL',
                                                   'GIT_COMMITTER_EMAIL', 'GIT_AUTHOR_EMAIL')]:
            del os.environ[key]

    def _run_entries(self):
        """Every command the hook ran, with the folder it ran in and the git environment it was given."""
        with open(self.run_log) as log:
            return [json.loads(line) for line in log if line.strip()]

    def runs(self):
        """Every command the hook actually ran, as argv lists."""
        return [entry['argv'] for entry in self._run_entries()]

    def resolve(self, hook, command, state=None, cwd=None):
        return hook._accounts(command, cwd or self.repo, state if state is not None else {})

    def each(self, command, state=None, cwd=None):
        """The same call resolved by every hook, so a divergence between them fails here."""
        return [(path, self.resolve(hook, command, {} if state is None else dict(state), cwd))
                for path, hook in zip(HOOK_PATHS, HOOKS)]

    # -- the block is one block ------------------------------------------------

    def test_the_account_block_is_identical_in_every_hook(self):
        blocks = {}
        for path in HOOK_PATHS:
            text = Path(path).read_text()
            blocks[path] = text[text.index(START):text.index(END) + len(END)]
        self.assertEqual(len(set(blocks.values())), 1, 'the account block has diverged between hooks')
        digest = hashlib.sha256(next(iter(blocks.values())).encode()).hexdigest()
        self.assertEqual(digest, BLOCK_SHA256,
                         'the account block changed: update BLOCK_SHA256')

    # -- what each call resolves to -------------------------------------------

    def test_a_push_carries_the_named_remotes_repository_and_not_origins(self):
        for path, resolved in self.each('git push personal main'):
            self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', path)

    def test_the_push_names_the_remote_it_reached_so_other_actions_are_not_stamped_with_it(self):
        """A chained `git fetch upstream && git push personal` must not record the fetch against the push."""
        for path, resolved in self.each('git push personal main'):
            self.assertEqual(resolved['pushed_remote'], 'personal', path)
        for path, resolved in self.each('git push'):
            self.assertEqual(resolved['pushed_remote'], 'origin', path)

    def test_a_remote_with_several_push_urls_records_every_destination(self):
        """git pushes to every `pushurl` a remote lists, so each is a destination of that one push."""
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.mirror'] = ['https://github.com/acme/app.git', 'git@github.com:personal/app.git']
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('git push mirror main'):
                self.assertEqual(resolved['pushed_repo'], 'acme/app', path)
                self.assertEqual(resolved['pushed'], [{'repo': 'acme/app', 'remote': 'mirror', 'host': 'github.com'},
                                                      {'repo': 'personal/app', 'remote': 'mirror', 'host': 'github.com'}], path)

    def test_a_push_to_a_remote_on_another_site_carries_that_site(self):
        """The same owner name on GitLab is a different place, so the push says which site it reached."""
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.personal'] = 'https://jdoe:secret@GitLab.com:443/acme/app.git'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('git push personal main'):
                self.assertEqual((resolved['pushed_repo'], resolved['pushed_host']), ('acme/app', 'gitlab.com'), path)

    def test_a_push_reports_the_same_host_its_checkout_does(self):
        """An SSH alias or an IPv6 address is read exactly as the project's git_host reads it, so the two match."""
        for url in ('git@github-work:jdoe/app.git', 'ssh://git@[2001:db8::1]:22/jdoe/app.git'):
            answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
            answers['remote.personal'] = url
            with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
                for path, hook in zip(HOOK_PATHS, HOOKS):
                    resolved = self.resolve(hook, 'git push personal main')
                    self.assertEqual(resolved['pushed_host'], hook._git_host(url), '%s / %s' % (path, url))

    def test_a_positional_repository_beats_dash_dash_repo(self):
        """git: when both `--repo` and a repository argument are given, the argument wins."""
        for command in ('git push --repo=origin personal main', 'git push --repo origin personal main'):
            for path, resolved in self.each(command):
                self.assertEqual(resolved['pushed_remote'], 'personal', '%s / %s' % (path, command))
        for path, resolved in self.each('git push --repo=personal'):
            self.assertEqual(resolved['pushed_remote'], 'personal', path)

    def test_the_push_url_loses_the_trailing_slash_git_returns(self):
        for path, resolved in self.each('git push personal main'):
            self.assertNotIn('/app/', resolved['pushed_repo'], path)
            self.assertFalse(resolved['pushed_repo'].endswith('/'), path)

    def test_a_push_carries_its_repository_and_no_committer_email(self):
        for path, resolved in self.each('git push personal main'):
            self.assertEqual(resolved, {'pushed_repo': 'jdoe-dev/app', 'pushed_remote': 'personal', 'pushed_host': 'github.com'}, path)
        self.assertNotIn(['git', 'config', '--get', 'user.email'], self.runs())

    def test_a_commit_resolves_nothing_and_reads_no_git_config(self):
        """The committer email is personal data nothing reads, so it is neither looked up nor sent."""
        for command in ('git commit -m "wip"', 'git commit -m one && git merge feature', 'git pull'):
            for path, resolved in self.each(command):
                self.assertIsNone(resolved, '%s / %s' % (path, command))
        self.assertEqual([argv for argv in self.runs() if argv[:2] == ['git', 'config']], [])

    def test_a_purely_local_git_call_resolves_nothing_and_runs_nothing(self):
        for path, resolved in self.each('git status --short'):
            self.assertIsNone(resolved, path)
        self.assertEqual(self.runs(), [])

    def test_gh_carries_an_account_and_no_destination(self):
        for path, resolved in self.each('gh pr list'):
            self.assertEqual(resolved, {'accounts': [{'platform': 'github', 'host': 'github.com',
                                                      'login': 'jdoe', 'source': 'command'}]}, path)
            self.assertNotIn('pushed_repo', resolved, path)

    def test_an_enterprise_host_is_recorded_as_itself(self):
        for path, resolved in self.each('gh pr list --hostname github.acme.com'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)
            self.assertEqual(resolved['accounts'][0]['login'], 'j.doe', path)

    def test_a_repo_url_names_the_host_it_points_at(self):
        for path, resolved in self.each('gh pr view --repo https://github.acme.com/acme/app'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)

    def test_a_token_in_the_environment_leaves_the_login_unknown(self):
        with patch.dict(os.environ, {'GH_TOKEN': FAKE_TOKEN}):
            for path, resolved in self.each('gh pr list'):
                self.assertIsNone(resolved, path)
        # gh's own login is never asked for; only the checkout's remote is read, to learn which host it is.
        self.assertEqual([argv for argv in self.runs() if argv[0] == 'gh'], [])

    def test_a_token_for_the_other_kind_of_host_leaves_the_login_known(self):
        """gh reads GH_TOKEN for github.com only, and GH_ENTERPRISE_TOKEN for an enterprise host only."""
        with patch.dict(os.environ, {'GH_ENTERPRISE_TOKEN': FAKE_TOKEN}):
            for path, resolved in self.each('gh api user'):
                self.assertEqual(resolved['accounts'][0]['login'], 'jdoe', path)
            for path, resolved in self.each('gh api user --hostname github.acme.com'):
                self.assertIsNone(resolved, path)
        with patch.dict(os.environ, {'GH_TOKEN': FAKE_TOKEN}):
            for path, resolved in self.each('gh api user --hostname github.acme.com'):
                self.assertEqual(resolved['accounts'][0]['login'], 'j.doe', path)
        # GITHUB_TOKEN reaches an enterprise host too inside a codespace, so it leaves that login unknown.
        with patch.dict(os.environ, {'GITHUB_TOKEN': FAKE_TOKEN}):
            for path, resolved in self.each('gh api user --hostname github.acme.com'):
                self.assertIsNone(resolved, path)

    def test_an_unreadable_indexed_config_pair_refuses_the_lookup(self):
        """A substituted GIT_CONFIG_KEY_n may override where a push goes, so nothing is read from the file instead."""
        for command in ('GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=$(cat k) GIT_CONFIG_VALUE_0=personal git push',
                        'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.pushDefault GIT_CONFIG_VALUE_0=$(cat v) git push'):
            for path, resolved in self.each(command):
                self.assertNotIn('pushed_repo', resolved or {}, '%s / %s' % (path, command))
        self.assertEqual([argv for argv in self.runs() if argv[:2] == ['git', 'config']], [])

    # -- the push remote follows git's own order -------------------------------

    def test_the_push_remote_falls_back_through_gits_own_order(self):
        answers = {'user.email': 'jdoe@gmail.com', 'branch': 'work',
                   'remote.origin': 'https://github.com/acme/app.git',
                   'remote.chosen': 'https://github.com/acme/chosen.git'}
        for setting in ('branch.work.pushRemote', 'remote.pushDefault', 'branch.work.remote'):
            with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps({**answers, setting: 'chosen'})}):
                for path, resolved in self.each('git push'):
                    self.assertEqual(resolved['pushed_repo'], 'acme/chosen', '%s via %s' % (path, setting))

    def test_an_explicitly_unset_variable_does_not_fall_back_to_the_hooks_own(self):
        """`env -u` and `unset` leave the shell without it, which is not the same as never having had it."""
        other = Path(self.home, 'hook.gitconfig')
        other.write_text('[remote]\n    pushDefault = personal\n')
        with patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': str(other)}):
            for path, resolved in self.each('env -u GIT_CONFIG_GLOBAL git push'):
                self.assertEqual(resolved['pushed_repo'], 'acme/app', path)

    def test_nothing_is_looked_up_from_a_folder_we_do_not_know(self):
        """git reads its configuration from the folder it runs in, so an unknown folder resolves nothing."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            resolved = hook._accounts('git push personal main', None, {})
            self.assertIsNone(resolved, path)
        self.assertEqual(self.runs(), [])

    def test_a_token_with_a_literal_prefix_and_a_substitution_is_still_a_token(self):
        for path, resolved in self.each('GH_TOKEN=gho_$(cat ~/.suffix) gh pr list'):
            self.assertIsNone(resolved, path)

    def test_gh_reads_the_host_from_the_checkouts_own_remote(self):
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.origin.url'] = 'git@github.acme.com:acme/app.git'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('gh pr list'):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)
                self.assertEqual(resolved['accounts'][0]['login'], 'j.doe', path)

    def test_push_repo_names_where_the_push_goes(self):
        """`git push --repo <repository>` names the destination, so its value is the remote."""
        for path, resolved in self.each('git push --repo personal'):
            self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', path)
            self.assertEqual(resolved['pushed_remote'], 'personal', path)

    def test_a_config_steering_variable_we_cannot_read_refuses_the_lookup(self):
        """A substituted `GIT_CONFIG_GLOBAL` would make git answer from the default file instead."""
        for path, resolved in self.each('GIT_CONFIG_GLOBAL=$(mktemp) git push'):
            self.assertIsNone(resolved, path)
        self.assertEqual(self.runs(), [])

    def test_an_override_we_cannot_read_leaves_the_push_unknown(self):
        for path, resolved in self.each('git --config-env=branch.main.pushRemote=MISSING push'):
            self.assertIsNone(resolved, path)

    def test_a_named_repository_is_not_resolved_against_this_folders_remote(self):
        """gh resolves an explicit `OWNER/REPO` against its own host, not whatever this checkout points at."""
        answers = __import__('json').loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.origin.url'] = 'git@github.acme.com:acme/app.git'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': __import__('json').dumps(answers)}):
            for path, resolved in self.each('gh pr view -R acme/app'):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.com', path)

    def test_gits_environment_configuration_steers_the_lookup(self):
        """`GIT_CONFIG_COUNT` with indexed pairs is how git takes configuration from the environment."""
        for path, resolved in self.each(
                'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.pushDefault GIT_CONFIG_VALUE_0=personal git push'):
            self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', path)

    def test_the_checkouts_remote_outranks_gh_host(self):
        """gh reads the repository's own remote before falling back to GH_HOST."""
        answers = __import__('json').loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.origin.url'] = 'git@github.acme.com:acme/app.git'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': __import__('json').dumps(answers),
                                     'GH_HOST': 'github.com'}):
            for path, resolved in self.each('gh pr list'):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)

    def test_an_unset_variable_is_part_of_the_question_a_memo_answers(self):
        """`unset GIT_CONFIG_GLOBAL` must not share an answer with a call that never had it."""
        hook = HOOKS[0]
        state = {}
        self.resolve(hook, 'git push', state)
        self.resolve(hook, 'unset GIT_CONFIG_GLOBAL; git push', state)
        # Asked again rather than answered from the first call's memo.
        asked = [call for call in self.runs() if call[-1] == 'remote.pushDefault']
        self.assertEqual(len(asked), 2, self.runs())

    def test_an_explicitly_empty_git_config_global_is_not_the_default_file(self):
        """Set empty, git reads no global file; the walk cannot tell that from `unset`, so the push is unknown."""
        for command in ('GIT_CONFIG_GLOBAL= git push', 'GIT_CONFIG_GLOBAL="" git push',
                        'export GIT_CONFIG_SYSTEM=; git push'):
            for path, resolved in self.each(command):
                self.assertNotIn('pushed_repo', resolved or {}, '%s / %s' % (path, command))

    def test_a_powershell_assignment_resolves_nothing_but_its_switch_still_counts(self):
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            before = hook._accounts('gh api user', self.repo, state)
            self.assertIsNone(hook._accounts('$env:GH_HOST = "github.acme.com"; gh auth switch --user bot',
                                             self.repo, state), path)
            self.assertEqual(before.get('accounts'), [], path)

    def test_a_call_that_may_not_have_run_resolves_nothing_but_still_switches(self):
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            before = hook._accounts('gh api user', self.repo, state)
            self.assertIsNone(hook._accounts('gh pr list', self.repo, state, sure=False), path)
            hook._accounts('gh auth switch --user bot', self.repo, state, sure=False)
            self.assertEqual(before.get('accounts'), [], path)

    def test_an_unexpanded_variable_is_never_an_identity_or_a_config_file(self):
        """The walk leaves `$REMOTE` as text; git sees whatever it expands to, so where the push went is unknown."""
        for command in ('git -c branch.main.pushRemote=$REMOTE push', 'GIT_CONFIG_GLOBAL=$CFG git push',
                        'GH_HOST=$HOST gh api user'):
            for path, resolved in self.each(command):
                self.assertIsNone(resolved, '%s / %s' % (path, command))

    def test_a_configured_value_is_read_as_git_prints_it(self):
        """git's output is final, so a `$` in it is literal; a value that is not one word is unknown, not absent."""
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.pushDefault'] = 'build$bot'
        answers['remote.build$bot'] = 'https://github.com/acme/bot.git'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('git push'):
                self.assertEqual(resolved['pushed_repo'], 'acme/bot', path)
        for remote in ('Build Bot', 'personal\norigin'):
            answers['remote.pushDefault'] = remote
            with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
                for path, resolved in self.each('git push'):
                    self.assertNotIn('pushed_repo', resolved or {}, '%s / %r' % (path, remote))

    def test_a_variable_the_shell_unset_does_not_reach_the_lookup(self):
        """Removing it from the child's environment, not just from our own reading of it."""
        other = Path(self.home, 'hook.gitconfig')
        other.write_text('[remote]\n    pushDefault = personal\n')
        with patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': str(other)}):
            for path, resolved in self.each('git push'):
                self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', path)
            for path, resolved in self.each('unset GIT_CONFIG_GLOBAL; git push'):
                self.assertEqual(resolved['pushed_repo'], 'acme/app', path)

    def test_an_optional_value_flag_does_not_swallow_the_remote(self):
        """`--force-with-lease` takes an optional value, so bare the next word is the remote."""
        for flag in ('--force-with-lease', '--signed'):
            for path, resolved in self.each('git push %s personal main' % flag):
                self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', '%s via %s' % (path, flag))
        # Its `=` form is one token, so the remote still follows.
        for path, resolved in self.each('git push --force-with-lease=main personal main'):
            self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', path)

    def test_a_config_env_override_is_honoured(self):
        """`--config-env=branch.main.pushRemote=VAR` names a configuration value held in a variable."""
        for path, resolved in self.each('VAR=personal git --config-env=branch.main.pushRemote=VAR push'):
            self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', path)

    def test_a_push_naming_no_remote_and_no_setting_uses_origin(self):
        for path, resolved in self.each('git push'):
            self.assertEqual(resolved['pushed_repo'], 'acme/app', path)

    # -- an export earlier in the turn still decides ---------------------------

    def test_an_export_in_an_earlier_call_does_not_decide_a_later_one(self):
        """These agents run each command in a fresh shell, so no export survives into the next call.

        The hook COMPUTES where the next command starts rather than asking the shell, which is what you do
        when the shell does not persist — so a carried export would attribute the call to an identity git
        never used.
        """
        other = Path(self.home, 'work.gitconfig')
        other.write_text('[remote]\n    pushDefault = personal\n')
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            self.resolve(hook, 'export GIT_CONFIG_GLOBAL=%s' % other, state)
            self.resolve(hook, 'export GH_HOST=github.acme.com', state)
            resolved = self.resolve(hook, 'git push', state)
            self.assertEqual(resolved['pushed_repo'], 'acme/app', path)
            resolved = self.resolve(hook, 'gh api user', state)
            self.assertEqual(resolved['accounts'][0]['host'], 'github.com', path)

    def test_an_inline_assignment_decides_the_call_it_prefixes(self):
        other = Path(self.home, 'work.gitconfig')
        other.write_text('[remote]\n    pushDefault = personal\n')
        for path, resolved in self.each('GIT_CONFIG_GLOBAL=%s git push' % other):
            self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', path)

    # -- git's own options decide which checkout and which configuration ------

    def test_a_c_option_resolves_the_checkout_it_names(self):
        """`git -C other push` reaches the other checkout's remote, not the one the call started in."""
        other = os.path.realpath(tempfile.mkdtemp())
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.personal@' + other] = 'git@github.com:acme/other-app.git'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('git -C %s push personal main' % other):
                self.assertEqual(resolved['pushed_repo'], 'acme/other-app', path)

    def test_a_c_config_override_beats_the_configured_push_remote(self):
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['branch.main.pushRemote'] = 'origin'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('git -c branch.main.pushRemote=personal push'):
                self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', path)
        # The override answers it outright, so git is never asked for it.
        self.assertNotIn(['git', 'config', '--get', 'branch.main.pushRemote'], self.runs())

    def test_two_calls_with_different_config_files_resolve_separately(self):
        """The memo keys on the environment, or the second call reuses the first one's answer."""
        work = Path(self.home, 'work.gitconfig')
        work.write_text('[remote]\n    pushDefault = personal\n')
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            first = self.resolve(hook, 'git push', state)
            second = self.resolve(hook, 'GIT_CONFIG_GLOBAL=%s git push' % work, state)
            self.assertEqual(first['pushed_repo'], 'acme/app', path)
            self.assertEqual(second['pushed_repo'], 'jdoe-dev/app', path)

    def test_nothing_is_resolved_after_a_source_or_an_eval(self):
        """The sourced text may have set git's configuration or a token to anything.

        Sequenced with `;`, so the git call surely runs and is not skipped for being uncertain.
        """
        for path, resolved in self.each('source ./.env; git push personal main'):
            self.assertIsNone(resolved, path)
        for path, resolved in self.each('eval "$(cat setup.sh)"; gh pr list'):
            self.assertIsNone(resolved, path)

    def test_a_call_run_as_another_user_resolves_that_users_identity_not_ours(self):
        for path, resolved in self.each('sudo -u deploy git push personal main'):
            self.assertIsNone(resolved, path)

    def test_a_command_that_rewires_its_remote_leaves_the_repository_unknown(self):
        """git's own `insteadOf` and `pushurl` rewrites are not reimplemented here."""
        for path, resolved in self.each(
                'git -c remote.personal.pushurl=git@github.com:other/x.git push personal main'):
            self.assertNotIn('pushed_repo', resolved or {}, path)

    def test_a_host_qualified_repository_names_its_own_host(self):
        """gh accepts `HOST/OWNER/REPO`, which named no host and fell through to dotcom."""
        for path, resolved in self.each('gh pr view --repo github.acme.com/acme/app'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)
            self.assertEqual(resolved['accounts'][0]['login'], 'j.doe', path)

    def test_a_token_the_walk_could_not_read_is_still_a_token(self):
        """`GH_TOKEN=$(...)` signs the call in as whoever owns it, which cannot be read offline."""
        for path, resolved in self.each('GH_TOKEN=$(cat ~/.work-token) gh pr create'):
            self.assertIsNone(resolved, path)
        self.assertEqual([argv for argv in self.runs() if argv[0] == 'gh'], [])

    def test_a_command_that_cleared_its_environment_does_not_inherit_ours(self):
        """`env -i` means the child sees nothing this process holds, so our own configuration must not stand in."""
        other = Path(self.home, 'hook.gitconfig')
        other.write_text('[remote]\n    pushDefault = personal\n')
        os.environ['GIT_CONFIG_GLOBAL'] = str(other)
        for path, resolved in self.each('env -i git push'):
            self.assertIsNone(resolved, path)

    def test_two_calls_with_different_indexed_config_resolve_separately(self):
        """git's `GIT_CONFIG_COUNT` pairs travel with the lookup, so the memo has to key on them too."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            first = self.resolve(hook, 'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.pushDefault '
                                       'GIT_CONFIG_VALUE_0=personal git push', state)
            second = self.resolve(hook, 'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.pushDefault '
                                        'GIT_CONFIG_VALUE_0=origin git push', state)
            self.assertEqual(first['pushed_repo'], 'jdoe-dev/app', path)
            self.assertEqual(second['pushed_repo'], 'acme/app', path)

    def test_a_home_the_call_chooses_decides_which_config_is_read(self):
        """git reads `$HOME/.gitconfig`, so a `HOME` the call sets has to reach the lookup and its memo."""
        other = tempfile.mkdtemp()
        Path(other, '.gitconfig').write_text('[remote]\n    pushDefault = personal\n')
        for path, resolved in self.each('HOME=%s git push' % other):
            self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', path)

    def test_a_config_path_with_a_space_still_steers_the_lookup(self):
        """A path is not an identity: `GIT_CONFIG_GLOBAL=/Work Config/gitconfig` is one value, spaces and all."""
        folder = Path(tempfile.mkdtemp(), 'Work Config')
        folder.mkdir()
        config = Path(folder, 'gitconfig')
        config.write_text('[remote]\n    pushDefault = personal\n')
        for path, resolved in self.each("GIT_CONFIG_GLOBAL='%s' git push" % config):
            self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', path)

    def test_a_cleared_environment_does_not_reuse_an_earlier_answer(self):
        """The memo keys on the cleared marker, or the `env -i` call answers with the destination before it."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            first = self.resolve(hook, 'git push personal main', state)
            second = self.resolve(hook, 'env -i git push personal main', state)
            self.assertEqual(first['pushed_repo'], 'jdoe-dev/app', path)
            self.assertIsNone(second, path)

    def test_a_push_to_a_url_records_that_url_as_the_destination(self):
        """`git push https://github.com/acme/app.git` names where it went; nothing is a remote there."""
        for path, resolved in self.each('git push https://github.com/acme/app.git main'):
            self.assertEqual(resolved['pushed_repo'], 'acme/app', path)
            self.assertNotIn('pushed_remote', resolved, path)

    def test_a_push_remote_we_cannot_read_is_never_origin(self):
        """A configured remote we cannot read leaves the destination unknown; `origin` was never reached."""
        for path, resolved in self.each('git -c branch.main.pushRemote=$(cat .r) push'):
            self.assertNotIn('pushed_repo', resolved or {}, path)
            self.assertNotIn('pushed_remote', resolved or {}, path)

    def test_the_repository_named_in_the_environment_decides_the_host(self):
        """gh reads `GH_REPO` exactly as it reads `--repo`, so it answers before the checkout's remote."""
        for path, resolved in self.each('GH_REPO=github.acme.com/acme/app gh pr list'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)
            self.assertEqual(resolved['accounts'][0]['login'], 'j.doe', path)

    def test_every_push_in_one_command_is_a_destination(self):
        """A mirror pushes twice; keeping only the first drops the repository the second one reached.

        Sequenced with `;`, so the second push surely runs and is not skipped for being uncertain.
        """
        for path, resolved in self.each('git push origin main; git push personal main'):
            self.assertEqual(resolved['pushed_repo'], 'acme/app', path)
            self.assertEqual(resolved['pushed'], [{'repo': 'acme/app', 'remote': 'origin', 'host': 'github.com'},
                                                  {'repo': 'jdoe-dev/app', 'remote': 'personal', 'host': 'github.com'}], path)

    def test_a_repository_named_as_a_positional_url_decides_the_host(self):
        """`gh pr view https://github.acme.com/...` names the enterprise host as plainly as `--repo` does."""
        for path, resolved in self.each('gh pr view https://github.acme.com/acme/app/pull/1'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)

    def test_a_repository_attached_to_its_option_is_still_a_repository(self):
        """gh accepts `-Rowner/repo` with no space, so it names a repository and the checkout is not consulted."""
        for path, resolved in self.each('gh pr view -Rgithub.acme.com/acme/app'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)
        self.assertNotIn(['git', 'remote', '-v'], self.runs())

    def test_a_call_that_adds_its_own_config_files_resolves_nothing(self):
        """git loads what an include names; this lookup cannot, so where the push went is unknown."""
        for path, resolved in self.each('git -c include.path=/tmp/extra.gitconfig push personal main'):
            self.assertIsNone(resolved, path)

    def test_the_lookups_share_the_turn_budget_rather_than_starting_a_second(self):
        """A hook killed at ten seconds cannot afford two independent budgets."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {'deadline': 1.0}
            self.assertEqual(hook._account_deadline(state), 1.0, path)
            self.assertNotIn('account_deadline', state, path)

    def test_a_url_an_option_carries_is_not_the_repository(self):
        """`--body https://...` is the text of a comment, not where the call acts."""
        for path, resolved in self.each('gh issue create --title bug --body https://github.acme.com/acme/app'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.com', path)
        for path, resolved in self.each('gh pr comment 12 --body https://ci.acme.dev/run/1'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.com', path)

    def test_a_positional_repository_operand_names_its_host(self):
        """`gh repo clone HOST/OWNER/REPO` and `OWNER/REPO` are gh's own operands."""
        for path, resolved in self.each('gh repo clone github.acme.com/acme/app'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)
        for path, resolved in self.each('gh repo view acme/app'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.com', path)

    def test_a_slashed_branch_or_file_is_not_a_repository(self):
        """Only `gh repo` takes `OWNER/REPO` as its operand; elsewhere a slashed word is a branch or a file."""
        for command in ('gh pr checkout fix/login', 'gh pr view feature/x', 'gh release upload v1 dist/app.zip'):
            for path, resolved in self.each(command):
                # The checkout's remote answers, as it does for any call that names no repository.
                self.assertEqual(resolved['accounts'][0]['host'], 'github.com', '%s / %s' % (path, command))
            self.assertIn(['git', 'remote', '-v'], self.runs(), command)

    def test_a_url_after_a_switch_or_an_equals_option_is_still_the_operand(self):
        """`--web` takes no value and `--title=x` carried its own, so the URL after either is the operand."""
        for command in ('gh pr view --web https://github.acme.com/acme/app/pull/1',
                        'gh pr view --repo=github.acme.com/acme/app 1'):
            for path, resolved in self.each(command):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', '%s / %s' % (path, command))

    def test_a_url_after_a_no_value_flag_is_the_operand(self):
        """`--approve`, `--squash` and the like take no value, so the PR URL after one names the host."""
        for command in ('gh pr review --approve https://github.acme.com/acme/app/pull/5',
                        'gh pr merge --squash --delete-branch https://github.acme.com/acme/app/pull/5'):
            for path, resolved in self.each(command):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', '%s / %s' % (path, command))

    def test_a_url_after_an_option_we_cannot_place_leaves_the_host_unknown(self):
        """Whether an unfamiliar option takes a value decides where the call acts, so the login is not guessed."""
        for path, resolved in self.each('gh pr view --some-new-flag https://github.acme.com/acme/app/pull/5'):
            self.assertIsNone(resolved, path)

    def test_a_branch_override_applies_only_to_the_branch_it_names(self):
        """git compares a key's subsection exactly: `branch.feature.*` does not configure branch `Feature`."""
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['branch'] = 'Feature'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('git -c branch.feature.pushRemote=personal push'):
                self.assertEqual(resolved['pushed_remote'], 'origin', path)
            for path, resolved in self.each('git -c branch.Feature.PUSHREMOTE=personal push'):
                self.assertEqual(resolved['pushed_remote'], 'personal', path)

    def test_a_body_that_looks_like_an_option_is_still_text(self):
        """`--body '--repo=…'` posts that text; it does not move the call to another repository."""
        for command in ("gh pr comment 12 --body '--repo=github.acme.com/acme/app'",
                        "gh issue create --title '--hostname=github.acme.com' --body x"):
            for path, resolved in self.each(command):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.com', '%s / %s' % (path, command))

    def test_a_gh_api_field_that_looks_like_an_option_is_still_a_field(self):
        """`gh api -f '--hostname=X'` sends that string as a parameter; the call still goes to github.com."""
        for command in ("gh api --method GET user -f '--hostname=github.acme.com'",
                        "gh api user -H '--hostname=github.acme.com'"):
            for path, resolved in self.each(command):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.com', '%s / %s' % (path, command))

    def test_the_last_repository_a_gh_call_names_wins(self):
        """gh's own parser keeps the last `-R`, so an override appended to a command is the one that ran."""
        for path, resolved in self.each('gh pr list -R acme/app -R github.acme.com/acme/app'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)

    def test_a_gh_command_that_acts_on_no_repository_ignores_the_checkout(self):
        """`gh api` and `gh search` use gh's default host, not the folder's remote."""
        for command in ('gh api user', 'gh search repos unbound'):
            for path, resolved in self.each(command):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.com', '%s / %s' % (path, command))
            self.assertNotIn(['git', 'remote', '-v'], self.runs(), command)

    def test_a_url_attached_to_an_option_is_not_the_repository(self):
        """`--body=<url>` is the option itself, carrying a comment's text."""
        for path, resolved in self.each('gh pr comment 12 --body=https://github.acme.com/acme/app'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.com', path)

    def test_a_url_in_a_search_query_is_not_a_repository(self):
        """Under `gh search` a URL is what is searched for, not where the call acts."""
        for path, resolved in self.each('gh search code https://github.acme.com/acme/app'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.com', path)

    def test_an_ssh_host_alias_in_the_remote_is_the_host_it_maps_to(self):
        """Two-account users point origin at an alias; gh, like ssh, talks to the host the alias names."""
        ssh = Path(self.home, '.ssh')
        ssh.mkdir(exist_ok=True)
        Path(ssh, 'config').write_text('Host github-work\n    HostName github.acme.com\n')
        bin_dir = tempfile.mkdtemp()
        Path(bin_dir, 'ssh').write_text(FAKE_SSH.format(python=sys.executable))
        Path(bin_dir, 'ssh').chmod(0o755)
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.origin.url'] = 'git@github-work:acme/app.git'
        env = {'FAKE_GIT_ANSWERS': json.dumps(answers), 'FAKE_SSH_LOG': os.path.join(bin_dir, 'ssh.jsonl'),
               'FAKE_SSH_SLEEP': '0', 'PATH': bin_dir + os.pathsep + os.environ['PATH']}
        with patch.dict(os.environ, env):
            for path, hook in zip(HOOK_PATHS, HOOKS):
                # ssh reads the account's own home, which the transfer tests point here the same way.
                with patch.object(hook, '_transfer_home', lambda home=self.home: home):
                    resolved = self.resolve(hook, 'gh pr list')
                self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)

    def test_gh_host_is_matched_against_the_host_an_ssh_alias_stands_for(self):
        """With GH_HOST naming the real host, a checkout reached through an alias for it is still the repository."""
        ssh = Path(self.home, '.ssh')
        ssh.mkdir(exist_ok=True)
        Path(ssh, 'config').write_text('Host github-work\n    HostName github.acme.com\n')
        bin_dir = tempfile.mkdtemp()
        Path(bin_dir, 'ssh').write_text(FAKE_SSH.format(python=sys.executable))
        Path(bin_dir, 'ssh').chmod(0o755)
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.origin.url'] = 'git@github-work:acme/app.git'
        env = {'FAKE_GIT_ANSWERS': json.dumps(answers), 'FAKE_SSH_LOG': os.path.join(bin_dir, 'ssh.jsonl'),
               'FAKE_SSH_SLEEP': '0', 'PATH': bin_dir + os.pathsep + os.environ['PATH']}
        with patch.dict(os.environ, env):
            for path, hook in zip(HOOK_PATHS, HOOKS):
                with patch.object(hook, '_transfer_home', lambda home=self.home: home):
                    resolved = self.resolve(hook, 'GH_HOST=github.acme.com gh pr list')
                self.assertEqual(resolved.get('gh_repo'), 'github.acme.com/acme/app', path)

    def test_two_ssh_aliases_for_one_host_are_one_host(self):
        """Remotes reached through two aliases that stand for the same host are on one host, so the pick stands."""
        ssh = Path(self.home, '.ssh')
        ssh.mkdir(exist_ok=True)
        Path(ssh, 'config').write_text('Host github-work github-personal\n    HostName github.acme.com\n')
        bin_dir = tempfile.mkdtemp()
        Path(bin_dir, 'ssh').write_text(FAKE_SSH.format(python=sys.executable))
        Path(bin_dir, 'ssh').chmod(0o755)
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.origin.url'] = 'git@github-work:acme/app.git'
        answers['remote.personal.url'] = 'git@github-personal:jdoe/app.git'
        env = {'FAKE_GIT_ANSWERS': json.dumps(answers), 'FAKE_SSH_LOG': os.path.join(bin_dir, 'ssh.jsonl'),
               'FAKE_SSH_SLEEP': '0', 'PATH': bin_dir + os.pathsep + os.environ['PATH']}
        with patch.dict(os.environ, env):
            for path, hook in zip(HOOK_PATHS, HOOKS):
                with patch.object(hook, '_transfer_home', lambda home=self.home: home):
                    resolved = self.resolve(hook, 'gh pr list')
                self.assertEqual(resolved.get('gh_repo'), 'github.acme.com/acme/app', path)

    def test_a_checkout_on_gh_host_needs_no_saved_login(self):
        """gh always knows GH_HOST, which an enterprise token in the environment signs in to."""
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.origin.url'] = 'https://ghe.corp.io/acme/app.git'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('GH_HOST=ghe.corp.io GH_ENTERPRISE_TOKEN=x gh pr list'):
                self.assertEqual((resolved or {}).get('gh_repo'), 'ghe.corp.io/acme/app', path)
            for path, resolved in self.each('gh pr list'):
                self.assertNotIn('gh_repo', resolved or {}, path)

    def test_gh_repo_does_not_steer_a_command_that_acts_on_no_repository(self):
        """gh reads GH_REPO only where it reads `--repo`, so `gh api` stays on its default host."""
        for path, resolved in self.each('GH_REPO=github.acme.com/acme/app gh api user'):
            self.assertEqual(resolved['accounts'][0]['host'], 'github.com', path)

    def test_a_push_to_a_url_follows_the_user_s_rewrite_rules(self):
        """`insteadOf` sends the push elsewhere, so the destination is where the rule sends it."""
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['insteadof'] = {'https://github.com/personal/': 'https://github.com/acme/'}
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('git push https://github.com/acme/app.git main'):
                self.assertEqual(resolved['pushed_repo'], 'personal/app', path)

    def test_a_powershell_assignment_of_an_identity_leaves_the_call_unknown(self):
        """`$env:GH_TOKEN = …` signs gh in, and the shell walk does not model PowerShell's assignments."""
        for path, resolved in self.each("$env:GH_TOKEN = 'x'; gh pr create"):
            self.assertIsNone(resolved, path)
        # An assignment of a name that decides nothing leaves the call resolvable.
        for path, resolved in self.each("$env:NODE_ENV = 'test'; gh pr create"):
            self.assertEqual(resolved['accounts'][0]['login'], 'jdoe', path)
        # The committer email no longer decides anything, so setting it leaves a push resolvable.
        for path, resolved in self.each("$env:GIT_COMMITTER_EMAIL = 'x@acme.com'; git push personal main"):
            self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', path)

    def test_the_windows_executable_names_are_still_git_and_gh(self):
        """`git.exe` and `Gh.exe` are the same programs the walk already lowercases and strips."""
        for command in ('git.exe push personal main', 'Gh.exe pr list'):
            for path, resolved in self.each(command):
                self.assertIsNotNone(resolved, '%s / %s' % (path, command))

    def test_a_push_to_a_url_follows_push_specific_rewrites_first(self):
        """git applies `pushInsteadOf` before `insteadOf` for a push."""
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['pushinsteadof'] = {'https://github.com/work/': 'https://github.com/acme/'}
        answers['insteadof'] = {'https://github.com/personal/': 'https://github.com/acme/'}
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('git push https://github.com/acme/app.git main'):
                self.assertEqual(resolved['pushed_repo'], 'work/app', path)

    def test_a_later_switch_in_the_turn_leaves_earlier_calls_unknown(self):
        """Accounts are read when the turn ends, so the call before `gh auth switch` would get the switched login."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            before = hook._accounts('gh pr list', self.repo, state)
            hook._accounts('gh auth switch --user acme-bot', self.repo, state)
            after = hook._accounts('gh pr create', self.repo, state)
            self.assertEqual(before.get('accounts'), [], path)
            self.assertEqual(after['accounts'][0]['login'], 'jdoe', path)

    def test_a_switch_on_one_host_keeps_the_login_on_another(self):
        """`gh auth switch -h <host>` changes that host's login only; with no host it may be any."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            dotcom = hook._accounts('gh api user', self.repo, state)
            acme = hook._accounts('gh api user --hostname github.acme.com', self.repo, state)
            hook._accounts('gh auth switch -h GitHub.acme.com --user j-doe-admin', self.repo, state)
            self.assertEqual(dotcom['accounts'][0]['login'], 'jdoe', path)
            self.assertEqual(acme.get('accounts'), [], path)
            hook._accounts('gh auth switch', self.repo, state)
            self.assertEqual(dotcom.get('accounts'), [], path)

    def test_an_attached_dash_h_switch_keeps_the_other_hosts_login(self):
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            dotcom = hook._accounts('gh api user', self.repo, state)
            acme = hook._accounts('gh api user --hostname github.acme.com', self.repo, state)
            hook._accounts('gh auth switch -hgithub.acme.com -u bot', self.repo, state)
            self.assertEqual(dotcom['accounts'][0]['login'], 'jdoe', path)
            self.assertEqual(acme.get('accounts'), [], path)

    def test_a_hostname_before_auth_still_marks_the_switch(self):
        """gh, like any cobra CLI, takes options before its subcommand: `gh --hostname X auth switch`."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            dotcom = hook._accounts('gh api user', self.repo, state)
            acme = hook._accounts('gh api user --hostname github.acme.com', self.repo, state)
            hook._accounts('gh --hostname github.acme.com auth switch --user bot', self.repo, state)
            self.assertEqual(dotcom['accounts'][0]['login'], 'jdoe', path)
            self.assertEqual(acme.get('accounts'), [], path)

    def test_gh_auth_takes_dash_h_as_its_host(self):
        """Under `gh auth`, `-h` is `--hostname`, in either the spaced or the attached form."""
        for command in ('gh auth status -h github.acme.com', 'gh auth status -hgithub.acme.com',
                        'gh auth switch -h github.acme.com -u j.doe',
                        # gh reads `-h` before the subcommand as the hostname too.
                        'gh -h github.acme.com auth status', 'gh auth -h github.acme.com status'):
            for path, resolved in self.each(command):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', '%s / %s' % (path, command))
                self.assertEqual(resolved['accounts'][0]['login'], 'j.doe', '%s / %s' % (path, command))

    def test_every_powershell_form_of_setting_an_identity_variable_is_refused(self):
        for command in ('${env:GIT_CONFIG_GLOBAL} = "work.gitconfig"; git push',
                        'Set-Item Env:GIT_CONFIG_GLOBAL "work.gitconfig"; git push',
                        'Set-Item -Path "Env:GH_HOST" github.acme.com; gh pr list',
                        '[Environment]::SetEnvironmentVariable("GH_TOKEN", "t"); gh pr list',
                        'Set-Item -LiteralPath Env:GIT_CONFIG_GLOBAL work.gitconfig; git push'):
            for path, resolved in self.each(command):
                self.assertIsNone(resolved, '%s / %s' % (path, command))

    def test_another_users_switch_leaves_our_accounts_alone(self):
        """`sudo -u deploy gh auth switch` changes deploy's login; only a repository-local git config write is shared."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            login = hook._accounts('gh api user', self.repo, state)
            push = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
            hook._accounts('sudo -u deploy gh auth switch --user bot', self.repo, state)
            hook._accounts('sudo -u deploy git config --global remote.origin.url https://x.example.com/a/b.git',
                           self.repo, state)
            hook._accounts('gh --help auth switch', self.repo, state)
            self.assertEqual(login['accounts'][0]['login'], 'jdoe', path)
            self.assertEqual(push['pushed_repo'], 'acme/app', path)
            hook._accounts('sudo -u deploy git config remote.origin.url https://x.example.com/a/b.git',
                           self.repo, state)
            self.assertNotIn('pushed_repo', push, path)

    def test_a_config_read_with_a_value_pattern_is_not_a_switch(self):
        """`git config --get remote.origin.url '<pattern>'` and its siblings only read, whatever follows the key."""
        for read in ("git config --get remote.origin.url '.*acme.*'", "git config --get-all remote.origin.url x",
                     "git config --get-regexp 'remote.origin.url' '.*'"):
            for path, hook in zip(HOOK_PATHS, HOOKS):
                state = {}
                push = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
                hook._accounts(read, self.repo, state)
                self.assertEqual(push['pushed_repo'], 'acme/app', '%s / %s' % (path, read))
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            push = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
            hook._accounts('sudo -u deploy git -C /srv/other config remote.origin.url https://x.example.com/a/b.git',
                           self.repo, state)
            self.assertEqual(push['pushed_repo'], 'acme/app', path)

    def test_the_short_no_value_flags_of_pr_merge_and_review_leave_the_url_the_operand(self):
        for command in ('gh pr merge -s https://github.acme.com/acme/app/pull/5',
                        'gh pr review -a https://github.acme.com/acme/app/pull/5',
                        'gh pr review --comment https://github.acme.com/acme/app/pull/5'):
            for path, resolved in self.each(command):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', '%s / %s' % (path, command))

    def test_a_login_read_in_one_folder_is_not_reused_in_another(self):
        """A relative GH_CONFIG_DIR names a different config in each folder, so each folder is asked."""
        other = tempfile.mkdtemp()
        users = {'github.com@' + os.path.realpath(self.repo): 'jdoe',
                 'github.com@' + os.path.realpath(other): 'jdoe-work'}
        with patch.dict(os.environ, {'GH_CONFIG_DIR': '.gh', 'FAKE_GH_USERS': json.dumps(users)}):
            for path, hook in zip(HOOK_PATHS, HOOKS):
                state = {}
                first = hook._accounts('gh api user', self.repo, state)
                second = hook._accounts('gh api user', other, state)
                self.assertEqual([first['accounts'][0]['login'], second['accounts'][0]['login']],
                                 ['jdoe', 'jdoe-work'], path)

    def test_editing_a_git_config_file_leaves_the_earlier_push_unknown(self):
        """A shell or file-tool write to a git config file can change every push, as a `git config` write does."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            for edit in (lambda state: hook._accounts("sed -i 's/jdoe/work/' ~/.gitconfig", self.repo, state),
                         lambda state: hook._account_tool_writes(
                             'Edit', {'file_path': os.path.join(self.repo, '.git', 'config')}, state)):
                state = {}
                push = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
                self.assertTrue(push.get('pushed_repo'), path)
                edit(state)
                self.assertNotIn('pushed_repo', push, path)

    def test_editing_gh_hosts_leaves_the_earlier_login_unknown(self):
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            login = hook._accounts('gh pr list', self.repo, state)
            self.assertEqual(login['accounts'][0]['login'], 'jdoe', path)
            hook._account_tool_writes('Write', {'file_path': '/home/j/.config/gh/hosts.yml', 'content': 'x'}, state)
            self.assertEqual(login.get('accounts'), [], path)

    def test_reading_a_git_config_file_is_not_a_switch(self):
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            push = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
            hook._accounts('cat ~/.gitconfig', self.repo, state)
            hook._account_tool_writes('Read', {'file_path': '/home/j/.gitconfig'}, state)
            # Content that only mentions the file, as a README might, changes nothing.
            hook._account_tool_writes('Write', {'file_path': '/tmp/README.md', 'content': 'edit ~/.gitconfig'}, state)
            self.assertEqual(push['pushed_repo'], 'acme/app', path)

    def test_a_turn_with_no_switch_keeps_every_push(self):
        """Reading a remote setting is not a switch, and nor is writing the committer one any more."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            push = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
            login = hook._accounts('gh pr list', self.repo, state)
            for call in ('git config remote.origin.url', 'git config user.email work@acme.com',
                         'git config --remove-section user'):
                hook._accounts(call, self.repo, state)
            self.assertEqual(push['pushed_repo'], 'acme/app', path)
            self.assertEqual(login['accounts'][0]['login'], 'jdoe', path)

    def test_gh_reads_the_checkout_remote_in_its_own_order(self):
        """gh prefers `upstream`, then `github`, then `origin`, then the rest; not `origin` alone."""
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.upstream.url'] = 'https://github.acme.com/acme/app.git'
        answers['remote.origin.url'] = 'https://github.com/jdoe/app.git'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('gh pr list'):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.acme.url'] = 'https://github.acme.com/acme/app.git'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('gh pr list'):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)

    def test_gh_set_default_picks_the_remote_for_the_login_and_the_repository(self):
        """`gh repo set-default` marks a remote with gh-resolved, which gh takes ahead of its name order for both the
        host it signs in to and the repository it acts on; a lookup that fails sends no repository."""
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        # One host: across hosts, which remotes gh keeps depends on the hosts it is signed in to.
        answers['remote.origin.url'] = 'https://github.acme.com/jdoe/app.git'
        answers['remote.backup.url'] = 'https://github.acme.com/acme/app.git'
        answers['remote.backup.gh-resolved'] = 'base'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('gh pr list'):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)
                self.assertEqual(resolved['gh_repo'], 'github.acme.com/acme/app', path)
        answers['remote.origin.gh-resolved'] = None
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('gh pr list'):
                self.assertNotIn('gh_repo', resolved or {}, path)

    def test_every_remotes_gh_resolved_is_read_in_one_lookup(self):
        """One `git config --get-regexp` reads every remote's gh-resolved, however many remotes the checkout has."""
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        for name in ('origin', 'personal', 'mirror'):
            answers['remote.%s.url' % name] = 'https://github.com/acme/%s.git' % name
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            resolved = self.resolve(HOOKS[0], 'gh pr list', {})
        self.assertEqual(resolved.get('gh_repo'), 'acme/origin')
        self.assertEqual(len([argv for argv in self.runs() if 'gh-resolved' in ' '.join(argv)]), 1, self.runs())

    def test_a_failed_gh_resolved_lookup_leaves_the_login_on_gh_name_order(self):
        """A gh-resolved that can't be read sends no repository, and the login keeps the first remote's host."""
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.origin.url'] = 'https://github.acme.com/jdoe/app.git'
        answers['remote.origin.gh-resolved'] = None
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, resolved in self.each('gh pr list'):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)
                self.assertNotIn('gh_repo', resolved, path)

    def test_config_parameters_set_on_the_command_decide_the_push_remote(self):
        """`GIT_CONFIG_PARAMETERS` is how `git -c` reaches git, so it reaches the lookup too."""
        for path, resolved in self.each("GIT_CONFIG_PARAMETERS=\"'remote.pushDefault'='personal'\" git push"):
            self.assertEqual(resolved['pushed_repo'], 'jdoe-dev/app', path)

    def test_skipping_the_system_config_reaches_the_lookup(self):
        """`GIT_CONFIG_NOSYSTEM` decides whether git reads the system file, so the lookup has to see it."""
        self.each('GIT_CONFIG_NOSYSTEM=1 git push')
        lookups = [entry for entry in self._run_entries() if entry['argv'][:3] == ['git', 'config', '--get']]
        self.assertTrue(lookups)
        self.assertTrue(all(entry['env'].get('GIT_CONFIG_NOSYSTEM') == '1' for entry in lookups))

    def test_account_lookups_start_the_turn_s_one_clock(self):
        """Run first, they start the clock the transfer walk reads, not a second one of their own."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            hook._accounts('git push personal main', self.repo, state)
            self.assertIn('deadline', state, path)
            self.assertNotIn('account_deadline', state, path)

    def test_a_push_url_whose_rewrite_cannot_be_read_records_no_destination(self):
        """With the budget spent the rules cannot be read, so the typed repository is not where it surely went."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            resolved = hook._accounts('git push https://github.com/acme/app.git main', self.repo, {'deadline': 0})
            self.assertNotIn('pushed_repo', resolved or {}, path)

    def test_git_s_set_and_unset_verbs_are_switches_too(self):
        """git 2.46 spells them `git config set|unset`; `git config get` only reads."""
        for switch in ('git config unset remote.origin.url',
                       'git config set remote.origin.url https://x.example.com/a/b.git'):
            for path, hook in zip(HOOK_PATHS, HOOKS):
                state = {}
                push = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
                hook._accounts(switch, self.repo, state)
                self.assertNotIn('pushed_repo', push, '%s / %s' % (path, switch))
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            push = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
            hook._accounts('git config get remote.origin.url', self.repo, state)
            self.assertEqual(push['pushed_repo'], 'acme/app', path)

    def test_a_gh_call_from_no_known_folder_resolves_nothing(self):
        """gh reads the checkout's remote before `GH_HOST`, so with no folder every answer is a guess."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            self.assertIsNone(hook._accounts('gh pr list', None, {}), path)
        self.assertEqual(self.runs(), [])
        # A call that names its repository never consults the checkout, so that one still resolves.
        for path, hook in zip(HOOK_PATHS, HOOKS):
            resolved = hook._accounts('gh pr view -R acme/app', None, {})
            self.assertEqual(resolved['accounts'][0]['host'], 'github.com', path)

    # -- through the turn log, where the folder is tracked across calls -------

    def test_a_call_is_resolved_from_the_folder_it_started_in(self):
        """A `cd` earlier in the same call must move the lookup once, not twice.

        The hook tracks where the persistent shell is; resolving from the folder the call ENDED in
        replayed the call's own `cd` a second time and reached `child/child`.
        """
        hook = load_module('claude-code/hooks/unbound.py')
        child = os.path.join(self.repo, 'child')
        os.makedirs(child, exist_ok=True)
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.personal@' + os.path.realpath(child)] = 'git@github.com:acme/child-app.git'
        events = [
            {'timestamp': '2026-10-22T16:39:58.000001Z',
             'event': {'hook_event_name': 'UserPromptSubmit', 'prompt': 'ship it', 'session_id': 's1',
                       'cwd': self.repo}},
            {'timestamp': '2026-10-22T16:40:00.250000Z',
             'event': {'hook_event_name': 'PostToolUse', 'tool_name': 'Bash',
                       'tool_input': {'command': 'cd child && git push personal main'}, 'tool_response': {}}},
        ]
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            entries = [e for e in _entries(hook.build_llm_exchange(events, cwd=self.repo))
                       if 'tool_use_id' in e]
        self.assertEqual([e.get('pushed_repo') for e in entries], ['acme/child-app'])

    def test_a_later_remote_change_withdraws_the_earlier_pushes_it_would_rewrite(self):
        """Destinations are read when the turn ends, so one read before `git remote set-url` would be the new URL."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            origin = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
            personal = hook._with_accounts({}, hook._accounts('git push personal main', self.repo, state), state)
            hook._accounts('git remote set-url origin https://github.com/personal/app.git', self.repo, state)
            self.assertNotIn('pushed_repo', origin, path)
            self.assertEqual(personal['pushed_repo'], 'jdoe-dev/app', path)
            # A URL rewrite can move any push, so it withdraws every one.
            hook._accounts('git config url.https://mirror.example.com/.insteadOf https://github.com/', self.repo, state)
            self.assertNotIn('pushed_repo', personal, path)
        for path, resolved in self.each('git push origin main; git remote set-url origin https://x.example.com/a/b.git'):
            self.assertNotIn('pushed_repo', resolved or {}, path)

    def test_a_gh_login_read_through_the_checkout_remote_moves_with_it(self):
        """`gh pr list` takes its host from the checkout's remote, so a later remote change would move it."""
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.origin.url'] = 'https://github.com/acme/app.git'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for path, hook in zip(HOOK_PATHS, HOOKS):
                state = {}
                checkout = hook._accounts('gh pr list', self.repo, state)
                named = hook._accounts('gh api user --hostname github.acme.com', self.repo, state)
                self.assertEqual(checkout['accounts'][0]['host'], 'github.com', path)
                hook._accounts('git remote set-url origin https://github.acme.com/acme/app.git', self.repo, state)
                self.assertEqual(checkout.get('accounts'), [], path)
                self.assertEqual(named['accounts'][0]['host'], 'github.acme.com', path)

    def test_a_branch_change_withdraws_a_push_the_branch_chose_and_keeps_a_named_one(self):
        """A bare `git push` reaches the remote the current branch's config names, read when the turn ends."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            bare = hook._with_accounts({}, hook._accounts('git push', self.repo, state), state)
            named = hook._with_accounts({}, hook._accounts('git push personal main', self.repo, state), state)
            self.assertEqual(bare['pushed_repo'], 'acme/app', path)
            hook._accounts('git checkout release', self.repo, state)
            self.assertNotIn('pushed_repo', bare, path)
            self.assertEqual(named['pushed_repo'], 'jdoe-dev/app', path)
        for path, resolved in self.each('git push; git switch release'):
            self.assertNotIn('pushed_repo', resolved or {}, path)

    def test_gh_repo_subcommands_that_act_on_no_checkout_ignore_its_remote(self):
        answers = json.loads(os.environ['FAKE_GIT_ANSWERS'])
        answers['remote.origin.url'] = 'https://github.acme.com/acme/app.git'
        with patch.dict(os.environ, {'FAKE_GIT_ANSWERS': json.dumps(answers)}):
            for command, host in (('gh repo list', 'github.com'), ('gh repo create acme/new --private', 'github.com'),
                                  ('gh repo view', 'github.acme.com')):
                for path, resolved in self.each(command):
                    self.assertEqual(resolved['accounts'][0]['host'], host, '%s / %s' % (path, command))

    def test_a_branch_change_keeps_a_named_push_equal_to_a_bare_one(self):
        """`git push` and `git push origin main` both reach acme/app; only the bare one followed the branch."""
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            bare = hook._with_accounts({}, hook._accounts('git push', self.repo, state), state)
            named = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
            hook._accounts('git checkout release', self.repo, state)
            self.assertNotIn('pushed_repo', bare, path)
            self.assertEqual(named['pushed_repo'], 'acme/app', path)

    def test_a_branch_change_keeps_a_named_push_that_one_call_also_made_bare(self):
        """In one call the two pushes collapse into one destination; the named one still reached it."""
        for command in ('git push; git push origin main', 'git push origin main; git push'):
            for path, hook in zip(HOOK_PATHS, HOOKS):
                state = {}
                both = hook._with_accounts({}, hook._accounts(command, self.repo, state), state)
                hook._accounts('git checkout release', self.repo, state)
                self.assertEqual(both.get('pushed_repo'), 'acme/app', '%s / %s' % (path, command))
            for path, resolved in self.each(command + '; git switch release'):
                self.assertEqual((resolved or {}).get('pushed_repo'), 'acme/app', '%s / %s' % (path, command))

    def test_removing_or_renaming_a_config_section_is_a_switch(self):
        """`--remove-section remote.origin` (or renaming it) moves origin's pushes and leaves the others."""
        for switch in ('git config --remove-section remote.origin', 'git config --rename-section remote.origin old',
                       'git config remove-section remote.origin'):
            for path, hook in zip(HOOK_PATHS, HOOKS):
                state = {}
                origin = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
                personal = hook._with_accounts({}, hook._accounts('git push personal main', self.repo, state), state)
                hook._accounts(switch, self.repo, state)
                self.assertNotIn('pushed_repo', origin, '%s / %s' % (path, switch))
                self.assertEqual(personal['pushed_repo'], 'jdoe-dev/app', '%s / %s' % (path, switch))

    def test_changing_what_is_included_is_a_switch(self):
        """An included file can set where a push goes, so a change to the includes moves it."""
        for switch in ('git config --local include.path /tmp/personal.gitconfig',
                       'git config includeIf.onbranch:main.path /tmp/personal.gitconfig',
                       'git config --remove-section include'):
            for path, hook in zip(HOOK_PATHS, HOOKS):
                state = {}
                push = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
                hook._accounts(switch, self.repo, state)
                self.assertNotIn('pushed_repo', push, '%s / %s' % (path, switch))
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            push = hook._with_accounts({}, hook._accounts('git push origin main', self.repo, state), state)
            hook._accounts('git config --get include.path', self.repo, state)
            self.assertEqual(push['pushed_repo'], 'acme/app', path)

    def test_a_scoped_remote_change_keeps_the_sibling_pushes_of_one_call(self):
        for path, hook in zip(HOOK_PATHS, HOOKS):
            state = {}
            both = hook._with_accounts({}, hook._accounts('git push origin main; git push personal main',
                                                          self.repo, state), state)
            self.assertEqual(len(both['pushed']), 2, path)
            hook._accounts('git remote set-url origin https://x.example.com/a/b.git', self.repo, state)
            self.assertEqual((both['pushed_repo'], both['pushed_remote']), ('jdoe-dev/app', 'personal'), path)
            self.assertNotIn('pushed', both, path)

    def test_options_before_the_gh_subcommand_keep_its_repository_scope(self):
        """`gh --limit 10 issue list` is still `issue list`, so GH_REPO decides its host."""
        with patch.dict(os.environ, {'GH_REPO': 'github.acme.com/acme/app'}):
            for path, resolved in self.each('gh --limit 10 issue list'):
                self.assertEqual(resolved['accounts'][0]['host'], 'github.acme.com', path)

    def test_the_claude_code_hook_withdraws_a_push_a_later_call_rewires(self):
        hook = load_module('claude-code/hooks/unbound.py')
        events = [
            {'timestamp': '2026-10-22T16:39:58.000001Z',
             'event': {'hook_event_name': 'UserPromptSubmit', 'prompt': 'ship it', 'session_id': 's1',
                       'cwd': self.repo}},
            {'timestamp': '2026-10-22T16:40:00.250000Z',
             'event': {'hook_event_name': 'PostToolUse', 'tool_name': 'Bash',
                       'tool_input': {'command': 'git push origin main'}, 'tool_response': {}}},
            {'timestamp': '2026-10-22T16:40:01.250000Z',
             'event': {'hook_event_name': 'PostToolUse', 'tool_name': 'Bash',
                       'tool_input': {'command': 'git remote set-url origin https://x.example.com/a/b.git'},
                       'tool_response': {}}},
        ]
        entries = [e for e in _entries(hook.build_llm_exchange(events, cwd=self.repo)) if 'tool_use_id' in e]
        self.assertEqual([e.get('pushed_repo') for e in entries], [None, None])

    # -- cost and safety -------------------------------------------------------

    def test_twenty_gh_calls_in_a_turn_resolve_the_login_once(self):
        hook = HOOKS[0]
        state = {}
        for _ in range(20):
            self.resolve(hook, 'gh pr list', state)
        # Two questions, each asked once: which host the checkout points at, and who is signed in there.
        self.assertEqual(self.runs(), [['git', 'remote', '-v'],
                                       ['gh', 'config', 'get', '-h', 'github.com', 'user']])

    def test_only_allowlisted_commands_are_ever_run(self):
        hook = HOOKS[0]
        state = {}
        for command in ('git push personal main', 'gh pr list', 'git commit -m wip', 'git clone https://x/y'):
            self.resolve(hook, command, state)
        allowed = hook._ACCOUNT_ALLOWED_RUNS
        for argv in self.runs():
            self.assertTrue(any(tuple(argv[:len(p)]) == p for p in allowed), argv)

    def test_no_token_from_ghs_own_config_reaches_the_payload(self):
        hook = HOOKS[0]
        resolved = self.resolve(hook, 'gh pr list', {})
        self.assertNotIn(FAKE_TOKEN, json.dumps(resolved))
        self.assertNotIn('file-only-login', json.dumps(resolved))
        # Nothing opened the file: the login came from the command.
        for argv in self.runs():
            self.assertNotIn('hosts.yml', ' '.join(argv))

    def test_an_exhausted_budget_stops_the_lookups_and_resolves_nothing(self):
        for path, hook in zip(HOOK_PATHS, HOOKS):
            resolved = self.resolve(hook, 'git push personal main', {'budget': -1.0})
            self.assertIsNone(resolved, path)

    def test_a_command_that_only_may_have_run_resolves_nothing(self):
        for path, resolved in self.each('false && git push personal main'):
            self.assertIsNone(resolved, path)

    def test_a_refused_lookup_never_raises(self):
        with patch.dict(os.environ, {'PATH': '/nonexistent'}):
            for path, resolved in self.each('git push personal main'):
                self.assertIsNone(resolved, path)


if __name__ == '__main__':
    unittest.main()
