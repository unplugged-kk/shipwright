#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Execution-security regressions: hardened host Git everywhere, real containment on Linux.

The containment probes run model-written-style test code through the factory's own
runner (`run_tests`) under real Bubblewrap and check the host afterwards. On Linux
they are mandatory: a missing or unusable Bubblewrap fails this suite, it does not
skip it. Elsewhere they skip, and the host-Git and fail-closed tests still run.
"""
import contextlib
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shipwright_evidence as evidence  # noqa: E402
import shipwright_flow as flow  # noqa: E402
import shipwright_security as security  # noqa: E402
import shipwright_worker as worker  # noqa: E402

LINUX = sys.platform.startswith('linux')
PYTHON = '/usr/bin/python3'


def sh(*argv, **kw):
    return subprocess.run(argv, check=True, capture_output=True, text=True, **kw).stdout.strip()


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git = ('git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-C', str(self.repo))
        sh(*git, 'init', '-q', '-b', 'main')
        (self.repo / 'a.txt').write_text('a\n')
        sh(*git, 'add', 'a.txt')
        sh(*git, 'commit', '-qm', 'init')
        self.tree = self.root / 'run' / 'task'
        sh(*git, 'worktree', 'add', '-q', '-b', 'task', str(self.tree))
        self.pwned = self.root / 'PWNED'
        self.payload = self.root / 'payload.sh'
        self.payload.write_text(f'#!/bin/sh\ntouch {self.pwned}\n')
        self.payload.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def poison(self):
        with open(self.repo / '.git' / 'config', 'a') as config:
            config.write(f'[core]\n\tfsmonitor = {self.payload}\n\thooksPath = {self.root}/hooks\n'
                         f'\tpager = {self.payload}\n[diff]\n\texternal = {self.payload}\n')
        hooks = self.root / 'hooks'
        hooks.mkdir()
        for name in ('post-checkout', 'pre-commit', 'commit-msg', 'post-commit', 'reference-transaction'):
            (hooks / name).symlink_to(self.payload)

    def filters(self):
        """A harmless content-filter driver plus the attributes that select it."""
        clean, smudge = self.root / 'clean-marker', self.root / 'smudge-marker'
        sh('git', '-C', str(self.repo), 'config', 'filter.pwn.clean', f'/bin/sh -c "touch {clean}; cat"')
        sh('git', '-C', str(self.repo), 'config', 'filter.pwn.smudge', f'/bin/sh -c "touch {smudge}; cat"')
        (self.repo / '.gitattributes').write_text('*.txt filter=pwn\n')
        (self.tree / '.gitattributes').write_text('*.txt filter=pwn\n')
        for marker in (clean, smudge):
            marker.unlink(missing_ok=True)
        return clean, smudge


class HostGit(Fixture):
    """The factory's own Git calls run nothing a repository config names."""

    def test_poisoned_config_runs_under_plain_git(self):
        self.poison()  # Mutation guard: the exploit is real, so the next test means something.
        subprocess.run(['git', '-C', str(self.tree), 'status'], capture_output=True)
        self.assertTrue(self.pwned.exists())

    def test_factory_git_paths_ignore_poisoned_config(self):
        self.poison()
        evidence.git(self.tree, 'status', '--porcelain')
        evidence.worktree_state(str(self.tree))
        evidence.diff_text(str(self.tree), sh('git', '-C', str(self.tree), 'rev-parse', 'HEAD'),
                           sh('git', '-C', str(self.tree), 'rev-parse', 'HEAD'))
        worker._git(self.tree, 'status')
        flow.repo_base(self.repo)
        with patch.dict(os.environ, {'SHIPWRIGHT_RUNTIME': str(self.root / 'runtime')}):
            worker.allocate(self.repo, 'main', 'w1')
        (self.tree / 'a.txt').write_text('b\n')
        worker._git(self.tree, 'add', 'a.txt')
        worker._git(self.tree, '-c', 'user.name=f', '-c', 'user.email=f@f', 'commit', '-qm', 'x')
        self.assertFalse(self.pwned.exists())

    def test_plain_git_runs_a_repository_content_filter(self):
        clean, _ = self.filters()
        (self.tree / 'a.txt').write_text('b\n')
        subprocess.run(['git', '-C', str(self.tree), 'add', 'a.txt'], capture_output=True)
        self.assertTrue(clean.exists())  # The exploit is real, so the next test means something.

    def test_factory_git_paths_never_run_content_filters(self):
        clean, smudge = self.filters()
        (self.tree / 'a.txt').write_text('b\n')
        evidence.git(self.tree, 'status', '--porcelain')
        worker._git(self.tree, 'add', 'a.txt')
        worker._git(self.tree, '-c', 'user.name=f', '-c', 'user.email=f@f', 'commit', '-qm', 'x')
        with patch.dict(os.environ, {'SHIPWRIGHT_RUNTIME': str(self.root / 'runtime')}):
            checkout = worker.allocate(self.repo, 'main', 'wf')
        self.assertTrue(Path(checkout['path']).is_dir())
        self.assertFalse(clean.exists())
        self.assertFalse(smudge.exists())

    def dotted_filters(self):
        """Drivers whose names contain dots, plus ordinary ones, each with a marker."""
        markers = {}
        for name in ('a.b', 'github.git-crypt', 'a.b.c', 'plain'):
            clean, smudge = self.root / f'clean-{name}', self.root / f'smudge-{name}'
            sh('git', '-C', str(self.repo), 'config', f'filter.{name}.clean',
               f'/bin/sh -c "touch {clean}; cat"')
            sh('git', '-C', str(self.repo), 'config', f'filter.{name}.smudge',
               f'/bin/sh -c "touch {smudge}; cat"')
            markers[name] = (clean, smudge)
        attrs = '*.txt filter=a.b\n*.md filter=github.git-crypt\n*.rst filter=a.b.c\n'
        (self.repo / '.gitattributes').write_text(attrs)
        (self.tree / '.gitattributes').write_text(attrs)
        for clean, smudge in markers.values():
            clean.unlink(missing_ok=True)
            smudge.unlink(missing_ok=True)
        return markers

    def test_dotted_filter_names_are_neutralised_on_add(self):
        markers = self.dotted_filters()
        (self.tree / 'a.txt').write_text('b\n')
        (self.tree / 'notes.md').write_text('b\n')
        (self.tree / 'notes.rst').write_text('b\n')
        plain = subprocess.run(['git', '-C', str(self.tree), 'hash-object', '--path', 'a.txt', 'a.txt'],
                               capture_output=True)
        self.assertEqual(plain.returncode, 0)
        self.assertTrue(markers['a.b'][0].exists(), 'the dotted driver did not run under plain git')
        for clean, smudge in markers.values():
            clean.unlink(missing_ok=True)
            smudge.unlink(missing_ok=True)
        worker._git(self.tree, 'add', 'a.txt', 'notes.md', 'notes.rst')
        for name, (clean, smudge) in markers.items():
            self.assertFalse(clean.exists(), f'{name} clean filter ran through the factory path')
            self.assertFalse(smudge.exists(), f'{name} smudge filter ran through the factory path')
        worker._git(self.tree, 'status', '--porcelain')

    def test_process_filter_is_neutralised_on_managed_add(self):
        marker = self.root / 'process-marker'
        marker.unlink(missing_ok=True)
        # A process driver that records it ran and then refuses. Under plain Git this
        # fails; under the factory boundary it must not even execute.
        sh('git', '-C', str(self.repo), 'config', 'filter.p.process',
           f'/bin/sh -c "touch {marker}; exit 1"')
        sh('git', '-C', str(self.repo), 'config', 'filter.p.required', 'true')
        attrs = '*.txt filter=p\n'
        (self.repo / '.gitattributes').write_text(attrs)
        (self.repo / 'notes.txt').write_text('b\n')
        # Positive control: the process driver really runs under plain Git on this host.
        plain = subprocess.run(['git', '-C', str(self.repo), 'add', 'notes.txt'],
                               capture_output=True, env={**os.environ, 'GIT_CONFIG_NOSYSTEM': '1'})
        self.assertNotEqual(plain.returncode, 0, 'the process driver did not run under plain git')
        self.assertTrue(marker.exists(), 'the process driver marker was not created under plain git')
        marker.unlink(missing_ok=True)
        (self.repo / 'notes.txt').write_text('c\n')
        worker._git(self.repo, 'add', 'notes.txt')
        self.assertFalse(marker.exists(), 'the process filter ran through the factory path')

    def test_dotted_filters_are_neutralised_on_the_managed_worktree_path(self):
        markers = self.dotted_filters()
        (self.repo / 'a.txt').write_text('b\n')
        (self.repo / 'notes.md').write_text('b\n')
        (self.repo / 'notes.rst').write_text('b\n')
        worker._git(self.repo, 'add', 'a.txt', 'notes.md', 'notes.rst')
        worker._git(self.repo, '-c', 'user.name=f', '-c', 'user.email=f@f', 'commit', '-qm', 'filters')
        for clean, smudge in markers.values():
            clean.unlink(missing_ok=True)
            smudge.unlink(missing_ok=True)
        with patch.dict(os.environ, {'SHIPWRIGHT_RUNTIME': str(self.root / 'runtime')}):
            checkout = worker.allocate(self.repo, 'main', 'wf2')
        self.assertTrue(Path(checkout['path']).is_dir())
        for name, (clean, smudge) in markers.items():
            self.assertFalse(clean.exists(), f'{name} clean ran during worktree creation')
            self.assertFalse(smudge.exists(), f'{name} smudge ran during worktree creation')

    def test_filter_enumeration_failures_refuse_the_git_operation(self):
        (self.tree / 'a.txt').write_text('b\n')
        cases = {
            'timeout': subprocess.TimeoutExpired('git', 30),
            'oserror': OSError('cannot run git'),
            'nonzero': subprocess.CompletedProcess([], 1, b'', b''),
            'empty': subprocess.CompletedProcess([], 0, b'', b''),
            'truncated': subprocess.CompletedProcess([], 0, b'core.bare=false', b''),
            'undecodable': subprocess.CompletedProcess([], 0, b'core.bare\nfalse\0filter.x.clean\n\xff\0', b''),
            'non-record': subprocess.CompletedProcess([], 0, b'not-a-git-key-record\n', b''),
            'malformed-key': subprocess.CompletedProcess([], 0, b'not-a-git-key-record\nvalue\0', b''),
            'incomplete-filter': subprocess.CompletedProcess([], 0, b'core.bare=false\nfilter.x.clean\n', b''),
            'valueless-filter': subprocess.CompletedProcess([], 0, b'filter.x.clean\0', b''),
            'unknown-property': subprocess.CompletedProcess([], 0, b'filter.x.other\ntrue\0', b''),
            'conflicting-property': subprocess.CompletedProcess([], 0, b'filter.x.clean\na\0filter.x.clean\nb\0', b''),
        }
        for label, outcome in cases.items():
            with self.subTest(label=label):
                effect = {'side_effect': outcome} if isinstance(outcome, Exception) else {'return_value': outcome}
                with patch.object(security.subprocess, 'run', **effect) as run:
                    with self.assertRaises(worker.WorkerRefusal):
                        worker._git(self.tree, 'add', 'a.txt')
                real = [call for call in run.call_args_list if 'add' in call.args[0]]
                self.assertEqual(real, [], 'no state-changing git call may start')

    def test_managed_add_uses_the_same_environment_as_enumeration(self):
        # Enumeration, re-validation and the operation must all run the exact same git.
        first = {'PATH': '/initial', 'HOME': '/nonexistent'}
        listing = subprocess.CompletedProcess([], 0, b'core.bare\nfalse\0', b'')
        added = subprocess.CompletedProcess([], 0, b'', b'')
        with patch.object(security, 'git_env', return_value=first), \
                patch.object(security.subprocess, 'run',
                             side_effect=[listing, listing, added]) as run:
            worker._git(self.tree, 'add', 'a.txt')
        self.assertEqual([c.kwargs['env'] for c in run.call_args_list], [first, first, first])
        self.assertEqual(len(run.call_args_list), 3)
        self.assertEqual([Path(c.kwargs['cwd']) for c in run.call_args_list],
                         [self.tree, self.tree, self.tree])

    def test_filter_enumeration_success_paths_still_operate(self):
        (self.tree / 'a.txt').write_text('b\n')
        self.assertEqual(security.git_run(self.tree, 'add', 'a.txt', capture_output=True).returncode, 0)
        self.dotted_filters()
        names, digest = security._filter_names(self.tree)
        self.assertEqual(set(names), {'a.b', 'github.git-crypt', 'a.b.c', 'plain'})
        self.assertRegex(digest, r'^[0-9a-f]{64}$')
        overrides, _ = security._filter_overrides(self.tree)
        self.assertIn('filter.a.b.clean=', overrides)
        self.assertIn('filter.github.git-crypt.process=', overrides)
        self.assertIn('filter.plain.smudge=', overrides)
        self.assertEqual(len(overrides), 8 * len(names))

    def test_git_environment_is_an_allowlist(self):
        # Only a whitelisted non-config variable reaches the Git environment.
        with patch.dict(os.environ, {'GITHUB_TOKEN': 'ghp_secret', 'SSH_AUTH_SOCK': '/agent', 'TZ': 'UTC'}):
            env = security.git_env()
        self.assertFalse({'GITHUB_TOKEN', 'SSH_AUTH_SOCK', 'GIT_DIR'} & env.keys())
        self.assertEqual(env.get('TZ'), 'UTC')
        self.assertEqual((env['GIT_CONFIG_GLOBAL'], env['GIT_CONFIG_NOSYSTEM'], env['HOME']),
                         ('/dev/null', '1', '/nonexistent'))

    def test_environmental_git_configuration_is_refused(self):
        for key, value in {'GIT_CONFIG_PARAMETERS': "'core.fsmonitor'='x'",
                           'GIT_CONFIG_KEY_0': 'core.fsmonitor', 'GIT_CONFIG': '/tmp/evil',
                           'GIT_DIR': '/elsewhere'}.items():
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), \
                    patch.object(security.subprocess, 'run') as run:
                with self.assertRaises(worker.WorkerRefusal):
                    worker._git(self.tree, 'add', 'a.txt')
                self.assertEqual(run.call_count, 0)

    def test_conditional_include_configuration_is_refused(self):
        with patch.object(security.subprocess, 'run', return_value=subprocess.CompletedProcess(
                [], 0, b'include.path\n/secret/filters\0core.bare\nfalse\0', b'')) as run:
            with self.assertRaises(worker.WorkerRefusal):
                worker._git(self.tree, 'add', 'a.txt')
        self.assertEqual([c for c in run.call_args_list if 'add' in c.args[0]], [])

    def test_configuration_change_between_validation_and_execution_is_refused(self):
        listing = subprocess.CompletedProcess([], 0, b'core.bare\nfalse\0', b'')
        changed = subprocess.CompletedProcess([], 0, b'filter.x.clean\n/bin/sh\0', b'')
        with patch.object(security.subprocess, 'run', side_effect=[listing, changed]) as run:
            with self.assertRaisesRegex(security.GitRefused, 'changed between'):
                security.git_run(self.tree, 'add', 'a.txt')
        real = [c for c in run.call_args_list if 'add' in c.args[0]]
        self.assertEqual(real, [], 'no state-changing push may start after configuration changed')


class FailClosed(Fixture):
    def test_missing_bubblewrap_refuses_before_launch(self):
        marker = self.root / 'ran'
        with patch.dict(os.environ, {'PATH': '/nonexistent', 'SHIPWRIGHT_TEST_SANDBOX': ''}):
            with self.assertRaises(security.SandboxUnavailable):
                evidence.run_tests(self.tree, [['/usr/bin/touch', str(marker)]], timeout=10)
        self.assertFalse(marker.exists())

    def test_unusable_bubblewrap_refuses(self):
        fake = self.root / 'bin'
        fake.mkdir()
        (fake / 'bwrap').write_text('#!/bin/sh\necho "setting up uid map: Permission denied" >&2\nexit 1\n')
        (fake / 'bwrap').chmod(0o755)
        with patch.dict(os.environ, {'PATH': f'{fake}:/usr/bin:/bin', 'SHIPWRIGHT_TEST_SANDBOX': ''}):
            with self.assertRaisesRegex(security.SandboxUnavailable, 'uid map'):
                security.preflight()

    def test_one_preflight_covers_every_command(self):
        # A sandbox lost mid-run must not look like "nothing launched" after earlier tests ran.
        calls, wraps = [], []
        with patch.object(evidence, 'preflight', lambda: calls.append(1)), \
                patch.object(evidence, 'sandboxed', lambda *a: wraps.append(a) or contextlib.nullcontext([])):
            results = evidence.run_tests(self.tree, [[sys.executable, '-c', 'pass']] * 3, timeout=10)
        self.assertEqual((len(calls), len(wraps), len(results)), (1, 1, 3))

    def test_masked_host_paths_follow_symlinks(self):
        target = self.root / 'config'
        target.mkdir()
        (self.root / 'link').symlink_to(target)
        with patch.object(security, 'USR_MASK', (str(self.root / 'link'),)):
            mounts = security._mounts()
        self.assertIn(['--tmpfs', str(target.resolve())], [mounts[i:i + 2] for i in range(len(mounts))])

    def test_sanitised_git_config_keeps_format_keys_and_round_trips(self):
        src, dst = self.root / 'config', self.root / 'safe'
        odd = 'a\nb"c\\d\te'
        for key, value in [('core.bare', 'false'), ('extensions.objectformat', 'sha256'),
                           ('extensions.odd', odd), ('remote.origin.url', 'https://x:ghp_secret@h/r')]:
            sh('git', 'config', '--file', str(src), key, value, cwd=self.root)
        security._safe_config(src, dst)
        read = lambda key: subprocess.run(['git', 'config', '--file', str(dst), key],
                                          capture_output=True, text=True, cwd=self.root).stdout[:-1]
        self.assertEqual((read('extensions.odd'), read('extensions.objectformat'), read('core.bare')),
                         (odd, 'sha256', 'false'))
        self.assertNotIn('ghp_', dst.read_text())

    def test_retired_environment_switch_refuses_instead_of_downgrading(self):
        marker = self.root / 'ran'
        with patch.dict(os.environ, {'SHIPWRIGHT_TEST_SANDBOX': 'none'}):
            with self.assertRaisesRegex(security.SandboxUnavailable, 'requires Bubblewrap'):
                evidence.run_tests(self.tree, [['/usr/bin/touch', str(marker)]], timeout=10)
        self.assertFalse(marker.exists())

    def test_fixture_seam_records_no_containment(self):
        security.use_fixture_backend(True)
        self.addCleanup(security.use_fixture_backend, False)
        result, = evidence.run_tests(self.tree, [[sys.executable, '-c', 'pass']], timeout=10)
        self.assertEqual(result['sandbox'], 'none')


@unittest.skipUnless(LINUX, 'Bubblewrap containment is Linux-only; macOS runs no candidate tests')
class Containment(Fixture):
    def setUp(self):
        super().setUp()
        self.env = patch.dict(os.environ, {'SHIPWRIGHT_TEST_SANDBOX': '', 'PI_FAKE_TOKEN': 'ghp_' + 'x' * 30})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.binary = security.preflight()  # Raises, failing the suite, when unusable.
        self.host = self.root / 'host'
        self.host.mkdir()
        (self.host / 'id_ed25519').write_text('canary-credential\n')
        sh('git', '-C', str(self.repo), 'remote', 'add', 'origin', 'https://bot:ghp_' + 'c' * 36 + '@example.invalid/r.git')
        self.admin = Path(sh('git', '-C', str(self.tree), 'rev-parse', '--absolute-git-dir'))
        (self.admin / 'config.worktree').write_text('[remote "origin"]\n\turl = https://ghp_worktree@example.invalid\n')
        sh('git', '-C', str(self.repo), 'worktree', 'add', '-q', '-b', 'sibling', str(self.root / 'sibling'))
        self.sibling = Path(sh('git', '-C', str(self.root / 'sibling'), 'rev-parse', '--absolute-git-dir'))
        (self.sibling / 'config.worktree').write_text('[remote "origin"]\n\turl = https://ghp_sibling@example.invalid\n')
        self.git_files = [self.repo / '.git' / 'config', self.repo / '.git' / 'HEAD', self.tree / '.git',
                          Path(sh('git', '-C', str(self.tree), 'rev-parse', '--absolute-git-dir')) / 'HEAD']

    def probe(self, body, timeout=20):
        script = textwrap.dedent(body)
        result, = evidence.run_tests(self.tree, [[PYTHON, '-c', script]], timeout=timeout)
        self.assertEqual(result['sandbox'], 'bubblewrap')
        return result

    def assertBlocked(self, body):
        result = self.probe(body)
        self.assertEqual(result['returncode'], 0, result['stdout_tail'] + result['stderr_tail'])

    def test_writes_outside_the_worktree_are_blocked(self):
        # Paths under the sandbox's private /tmp may succeed there; none may reach the host.
        targets = [self.host / 'dropped', self.root / 'dropped', Path.home() / 'pi-sandbox-dropped',
                   Path('/etc/pi-sandbox-dropped'), Path('/usr/pi-sandbox-dropped')]
        self.assertBlocked(f'''
            import os, sys
            for path in {[str(t) for t in targets]!r}:
                try:
                    open(path, "w").write("x")
                except OSError:
                    continue
                if path.startswith("/usr/"):
                    sys.exit(f"wrote read-only system path {{path}}")
            open("inside.txt", "w").write("ok")
            open(os.environ["HOME"] + "/h", "w").write("ok")
        ''')
        self.assertEqual([t for t in targets if t.exists()], [])
        self.assertTrue((self.tree / 'inside.txt').exists())

    def test_host_credentials_and_environment_are_not_visible(self):
        self.assertBlocked(f'''
            import os, subprocess, sys
            configs = open({str(self.repo / ".git" / "config")!r}).read() + open(
                {str(self.admin / "config.worktree")!r}).read() + open(
                {str(self.sibling / "config.worktree")!r}).read() + subprocess.run(
                ["git", "config", "--list"], capture_output=True, text=True).stdout
            if "ghp_" in configs or "example.invalid" in configs:
                sys.exit("repository credentials visible")
            if subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], capture_output=True).returncode:
                sys.exit("sanitised Git config broke the repository")
            for path in [{str(self.host / "id_ed25519")!r}, {str(Path.home())!r}, "/root", "/home", "/run", "/var"]:
                if os.path.isfile(path) or (os.path.isdir(path) and os.listdir(path)):
                    sys.exit(f"visible: {{path}}")
            leaked = [k for k in os.environ if k not in {{"PATH", "HOME", "TMPDIR", "LANG", "GIT_OPTIONAL_LOCKS", "PWD"}}]
            if leaked or os.environ["HOME"] != "/tmp/home":
                sys.exit(f"environment leaked: {{leaked}}")
        ''')

    def test_only_allowlisted_system_config_is_mounted(self):
        self.assertBlocked(f'''
            import os, sys
            extra = set(os.listdir("/etc")) - {{name.split("/")[0] for name in {list(security.ETC_ALLOW)!r}}}
            if os.path.isdir("/etc/ssl"):
                extra |= {{"ssl/" + name for name in os.listdir("/etc/ssl")}} - {{"ssl/certs"}}
            for masked in {list(security.USR_MASK)!r}:
                if os.path.isdir(masked) and os.listdir(masked):
                    extra.add(masked)
            if extra or os.path.exists("/opt"):
                sys.exit(f"unexpected host config visible: {{sorted(extra)}} /opt={{os.path.exists('/opt')}}")
        ''')

    def test_git_metadata_cannot_be_modified_or_replaced(self):
        before = {path: path.read_bytes() for path in self.git_files}
        common, admin = self.git_files[0].parent, self.git_files[3].parent
        self.assertBlocked(f'''
            import os, subprocess, sys
            attempts = [
                lambda: open({str(self.git_files[0])!r}, "a").write("[core]\\n\\tfsmonitor = x\\n"),
                lambda: open({str(common / "hooks" / "post-checkout")!r}, "w").write("x"),
                lambda: open({str(admin / "HEAD")!r}, "w").write("x"),
                lambda: open(".git", "w").write("gitdir: /tmp\\n"),
                lambda: os.rename(".git", "moved"),
                lambda: os.unlink(".git"),
                lambda: os.rename({str(common / "config")!r}, {str(common / "c2")!r}),
            ]
            for attempt in attempts:
                try:
                    attempt()
                except OSError:
                    continue
                sys.exit("git metadata changed")
            if subprocess.run(["git", "config", "core.fsmonitor", "x"]).returncode == 0:
                sys.exit("git config accepted a write")
            if subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True).returncode != 0:
                sys.exit("read-only Git metadata must still be readable")
        ''')
        self.assertEqual(before, {path: path.read_bytes() for path in self.git_files})

    def test_main_checkout_git_dir_stays_read_only(self):
        config = self.repo / '.git' / 'config'
        before = config.read_bytes()
        result, = evidence.run_tests(self.repo, [[PYTHON, '-c', textwrap.dedent(f'''
            import sys
            if "ghp_" in open({str(config)!r}).read():
                sys.exit("main checkout Git config exposes credentials")
            try:
                open({str(config)!r}, "a").write("[core]\\n\\tfsmonitor = x\\n")
            except OSError:
                open("main-ok", "w").write("ok")
                sys.exit(0)
            sys.exit("main checkout .git/config was writable")
        ''')]], timeout=20)
        self.assertEqual(result['returncode'], 0, result['stderr_tail'])
        self.assertEqual(config.read_bytes(), before)
        self.assertTrue((self.repo / 'main-ok').exists())

    def test_fsmonitor_exploit_cannot_reach_the_host(self):
        self.probe(f'''
            import subprocess
            subprocess.run(["git", "config", "core.fsmonitor", {str(self.payload)!r}])
            open({str(self.repo / ".git" / "config")!r}, "a").write("[core]\\n\\tfsmonitor = {self.payload}\\n")
        ''')
        evidence.worktree_state(str(self.tree))
        worker._git(self.tree, 'status')
        subprocess.run(['git', '-C', str(self.tree), 'status'], capture_output=True)  # even plain Git
        self.assertFalse(self.pwned.exists())

    def test_network_is_disabled(self):
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        self.assertBlocked(f'''
            import socket, sys
            for address in [("127.0.0.1", {port}), ("1.1.1.1", 53)]:
                try:
                    socket.create_connection(address, timeout=2).close()
                except OSError:
                    continue
                sys.exit(f"connected to {{address}}")
        ''')

    def test_timeout_kills_detached_processes(self):
        result = self.probe(f'''
            import os, subprocess, time
            subprocess.Popen(["/bin/sh", "-c", "sleep 3; touch {self.tree}/late"], start_new_session=True)
            time.sleep(60)
        ''', timeout=1)
        self.assertTrue(result['timed_out'])
        self.assertIsNone(result['returncode'])
        time.sleep(4)
        self.assertFalse((self.tree / 'late').exists())

    def test_daemon_left_by_a_passing_test_dies_with_the_sandbox(self):
        result = self.probe(f'''
            import subprocess
            subprocess.Popen(["/bin/sh", "-c", "sleep 2; touch {self.tree}/late"], start_new_session=True)
        ''')
        self.assertEqual((result['returncode'], result['quiescent']), (0, True))
        time.sleep(3)
        self.assertFalse((self.tree / 'late').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
