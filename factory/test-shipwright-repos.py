#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""M2 minimum onboarding registry: registration validates the profile, not just the path."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).with_name('shipwright')
MODULE = runpy.run_path(str(CLI))
FACTS = ('languages', 'build', 'test', 'ci', 'toolchain', 'security', 'operational')


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='pi-reg-'))
        self.addCleanup(subprocess.run, ['rm', '-rf', str(self.tmp)], check=False)
        self.store = self.tmp / 'store'
        self.repo = self.tmp / 'repo'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(self.repo)], check=True)
        self.commit('base')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], capture_output=True, text=True)

    def commit(self, message):
        self.git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', message)
        return self.git('rev-parse', 'HEAD').stdout.strip()

    def call(self, *args, env=None):
        return subprocess.run([sys.executable, str(CLI), '--store', str(self.store), *args],
                              capture_output=True, text=True, timeout=60, env=env)

    def profile(self, **overrides):
        profile = {'version': 1, 'identity': 'fixture', 'path': str(self.repo.resolve()),
                   'default_branch': 'main', 'observed_at': self.git('rev-parse', 'HEAD').stdout.strip(),
                   'platform': 'ubuntu', 'languages': ['python'],
                   'build': {'command': 'make build'}, 'test': {'command': 'make check'},
                   'ci': {'required': ['make check']}, 'toolchain': {'python': '3.15'},
                   'security': {'secrets': 'operator env only'},
                   'operational': {'activation': 'never from a factory run'},
                   'provenance': {fact: {'source': 'fixture', 'method': 'static-read', 'confidence': 'high'}
                                  for fact in FACTS}}
        profile.update(overrides)
        path = self.tmp / 'profile.json'
        path.write_text(json.dumps(profile))
        return path

    def add(self, path, ident='fixture'):
        return self.call('repo', 'add', ident, str(self.repo), str(path))

    def mandate(self, ident='demo'):
        plan = self.tmp / 'plan.json'
        plan.write_text(json.dumps({'title': 'T', 'concurrency': 1, 'tasks': [
            {'id': 'a', 'description': 'd', 'acceptance': ['x'], 'dependencies': [],
             'scope': ['src'], 'tests': [['true']], 'max_attempts': 1, 'timeout': 30}]}))
        return self.call('mandate', 'create', ident, str(self.repo), str(plan))

    def test_valid_registration_records_identity_path_profile_and_platform(self):
        self.assertEqual(self.call('init').returncode, 0)
        profile = self.profile(observed_at=self.git('rev-parse', 'HEAD').stdout.strip())
        run = self.add(profile)
        self.assertEqual(run.returncode, 0, run.stderr)
        listed = json.loads(self.call('repo', 'list').stdout)
        self.assertEqual([row['id'] for row in listed], ['fixture'])
        self.assertEqual(listed[0]['platform'], 'ubuntu')
        shown = json.loads(self.call('repo', 'show', 'fixture').stdout)
        self.assertEqual(shown['profile']['path'], str(self.repo.resolve()))
        self.assertEqual(shown['profile']['provenance']['test']['confidence'], 'high')
        self.assertEqual(self.mandate().returncode, 0, 'a registered fresh repository may host a mandate')

    def test_unknown_repository_cannot_host_a_mandate(self):
        self.call('init')
        self.profile()  # written but never registered
        run = self.mandate()
        self.assertEqual(run.returncode, 1)
        self.assertIn('no repository is registered', run.stderr)

    def test_proposal_needs_a_fresh_registered_repository_before_reservation(self):
        self.assertEqual(self.call('init').returncode, 0)
        goal = self.tmp / 'objective.txt'
        goal.write_text('Inspect this fixture')
        agent = self.tmp / 'empty-agent'
        agent.mkdir()
        env = {**os.environ, 'PI_CODING_AGENT_DIR': str(agent), 'SHIPWRIGHT_PI_BIN': '/bin/false',
               'SHIPWRIGHT_RUNTIME': str(self.tmp / 'isolated-runtime')}
        args = ('factory', 'plan', 'propose', 'demo', str(self.repo), str(goal), '--allow-model-calls')
        for reason in ('no repository is registered', 'repository profile is stale'):
            with self.subTest(reason=reason):
                events = self.store / 'events.tsv'
                before = events.read_bytes()
                result = self.call(*args, env=env)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(reason, result.stderr)
                self.assertEqual(events.read_bytes(), before)
                self.assertFalse((self.tmp / 'isolated-runtime').exists())
            if reason == 'no repository is registered':
                self.assertEqual(self.add(self.profile()).returncode, 0)
                self.commit('profile is now stale')

    def test_unregistered_path_is_refused_even_when_another_repo_is_registered(self):
        self.call('init')
        observed = self.git('rev-parse', 'HEAD').stdout.strip()
        self.assertEqual(self.add(self.profile(observed_at=observed)).returncode, 0)
        other = self.tmp / 'other'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(other)], check=True)
        subprocess.run(['git', '-C', str(other), '-c', 'user.name=t', '-c', 'user.email=t@t',
                        'commit', '-q', '--allow-empty', '-m', 'b'], check=True)
        plan = self.tmp / 'plan.json'
        plan.write_text(json.dumps({'title': 'T', 'concurrency': 1, 'tasks': []}))
        run = self.call('mandate', 'create', 'demo', str(other), str(plan))
        self.assertEqual(run.returncode, 1)
        self.assertIn('not registered', run.stderr)

    def test_invalid_path_is_refused(self):
        self.call('init')
        missing = self.tmp / 'absent'
        run = self.call('repo', 'add', 'fixture', str(missing), str(self.profile()))
        self.assertEqual(run.returncode, 1)
        self.assertIn('cannot resolve repository HEAD', run.stderr)

    def test_missing_profile_file_is_refused(self):
        self.call('init')
        run = self.call('repo', 'add', 'fixture', str(self.repo), str(self.tmp / 'absent.json'))
        self.assertEqual(run.returncode, 1)
        self.assertIn('profile', run.stderr)

    def test_stale_profile_is_refused_at_registration_and_at_use(self):
        self.call('init')
        profile = self.profile(observed_at=self.git('rev-parse', 'HEAD').stdout.strip())
        self.assertEqual(self.add(profile).returncode, 0)
        self.commit('moves HEAD past the profile')
        run = self.mandate()
        self.assertEqual(run.returncode, 1)
        self.assertIn('stale', run.stderr)
        fresh = self.call('repo', 'add', 'second', str(self.repo), str(profile))
        self.assertEqual(fresh.returncode, 1, 'a stale profile cannot be registered')

    def test_stale_profile_refreshes_in_place_and_preserves_mandate_bindings(self):
        self.call('init')
        observed = self.git('rev-parse', 'HEAD').stdout.strip()
        self.assertEqual(self.add(self.profile(observed_at=observed)).returncode, 0)
        registered_at = json.loads((self.store / 'repos.json').read_text())['repos']['fixture']['registered_at']
        first_head = self.git('rev-parse', 'HEAD').stdout.strip()
        self.assertEqual(self.mandate().returncode, 0)
        advance = self.commit('advance past the registered head')
        refused = self.mandate('demo2')
        self.assertEqual(refused.returncode, 1)
        self.assertIn('stale', refused.stderr)
        run = self.call('repo', 'refresh', 'fixture', str(self.profile(observed_at=advance)))
        self.assertEqual(run.returncode, 0, run.stderr)
        shown = json.loads(self.call('repo', 'show', 'fixture').stdout)
        self.assertEqual((shown['id'], shown['profile']['identity'], shown['profile']['path']),
                         ('fixture', 'fixture', str(self.repo.resolve())))
        self.assertEqual((shown['registered_at'], shown['profile']['observed_at']), (registered_at, advance))
        self.assertEqual(shown['history'][-1]['observed_at'], first_head)
        self.assertEqual(self.mandate('demo2').returncode, 0, 'a refreshed repository hosts a new mandate')

    def test_refresh_cannot_take_over_an_identity_or_path(self):
        self.call('init')
        observed = self.git('rev-parse', 'HEAD').stdout.strip()
        self.assertEqual(self.add(self.profile(observed_at=observed)).returncode, 0)
        advance = self.commit('advance')
        other = self.tmp / 'other'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(other)], check=True)
        subprocess.run(['git', '-C', str(other), '-c', 'user.name=t', '-c', 'user.email=t@t',
                        'commit', '-q', '--allow-empty', '-m', 'b'], check=True)
        other_head = subprocess.run(['git', '-C', str(other), 'rev-parse', 'HEAD'], capture_output=True,
                                    text=True).stdout.strip()
        registry = self.store / 'repos.json'
        before = registry.read_bytes()
        for label, profile in (
                ('identity', self.profile(identity='other', observed_at=advance)),
                ('path', self.profile(path=str(other), observed_at=other_head)),
                ('stale', self.profile(observed_at=observed)),
                ('platform', self.profile(platform='windows', observed_at=advance))):
            with self.subTest(label=label):
                run = self.call('repo', 'refresh', 'fixture', str(profile))
                self.assertEqual(run.returncode, 1, run.stdout)
                self.assertEqual(registry.read_bytes(), before, 'a refused refresh changes nothing')
        missing = self.call('repo', 'refresh', 'absent', str(self.profile(observed_at=advance)))
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(registry.read_bytes(), before)

    def test_refresh_refuses_replacement_at_registered_path(self):
        self.call('init')
        head = self.git('rev-parse', 'HEAD').stdout.strip()
        self.assertEqual(self.add(self.profile(observed_at=head)).returncode, 0)
        self.repo.rename(self.tmp / 'original')
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(self.repo)], check=True)
        replacement_head = self.commit('different repository at registered path')
        registry = self.store / 'repos.json'
        before = registry.read_bytes()
        run = self.call('repo', 'refresh', 'fixture', str(self.profile(observed_at=replacement_head)))
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertIn('repository continuity', run.stderr)
        self.assertEqual(registry.read_bytes(), before)

    def test_profile_must_describe_this_repository(self):
        self.call('init')
        observed = self.git('rev-parse', 'HEAD').stdout.strip()
        wrong_path = self.call('repo', 'add', 'fixture', str(self.repo),
                               str(self.profile(path=str(self.tmp), observed_at=observed)))
        self.assertEqual(wrong_path.returncode, 1)
        self.assertIn('path does not match', wrong_path.stderr)
        wrong_ident = self.call('repo', 'add', 'fixture', str(self.repo),
                                str(self.profile(identity='other', observed_at=observed)))
        self.assertEqual(wrong_ident.returncode, 1)
        self.assertIn('identity does not match', wrong_ident.stderr)

    def test_malformed_profiles_are_refused_with_the_missing_field(self):
        self.call('init')
        observed = self.git('rev-parse', 'HEAD').stdout.strip()
        cases = {
            'version': {'version': 2},
            'platform': {'platform': 'windows'},
            'languages': {'languages': []},
            'provenance': {'provenance': {}},
            'build': {'build': {}},
        }
        for field, override in cases.items():
            with self.subTest(field=field):
                override.setdefault('observed_at', observed)
                run = self.add(self.profile(**override), ident=f'bad-{field}')
                self.assertEqual(run.returncode, 1, run.stdout)
                self.assertNotIn('Traceback', run.stderr)

    def test_duplicate_identity_and_path_are_refused(self):
        self.call('init')
        observed = self.git('rev-parse', 'HEAD').stdout.strip()
        self.assertEqual(self.add(self.profile(observed_at=observed)).returncode, 0)
        again = self.add(self.profile(observed_at=observed))
        self.assertEqual(again.returncode, 1)
        self.assertIn('already registered', again.stderr)
        same_path = self.add(self.profile(observed_at=observed, identity='other'), ident='other')
        self.assertEqual(same_path.returncode, 1)
        self.assertIn('path is already registered', same_path.stderr)

    def test_inspection_does_not_rewrite_the_registry(self):
        self.call('init')
        observed = self.git('rev-parse', 'HEAD').stdout.strip()
        self.assertEqual(self.add(self.profile(observed_at=observed)).returncode, 0)
        registry = self.store / 'repos.json'
        before = registry.read_bytes()
        self.assertEqual(self.call('repo', 'list').returncode, 0)
        self.assertEqual(self.call('repo', 'show', 'fixture').returncode, 0)
        self.assertEqual(registry.read_bytes(), before)
        self.assertEqual(json.loads(before)['version'], 1)


class ProfileGenerator(unittest.TestCase):
    """The onboarding generator must emit a profile the control plane accepts."""

    def test_generated_profile_registers(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'app'
            (root / 'src').mkdir(parents=True)
            (root / 'src/app.py').write_text('x = 1\n')
            (root / 'Makefile').write_text('all:\n\ttrue\n')
            env = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
                   'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid'}
            subprocess.run(['git', 'init', '-q', '-b', 'main', str(root)], check=True)
            subprocess.run(['git', '-C', str(root), 'add', '-A'], check=True)
            subprocess.run(['git', '-C', str(root), 'commit', '-qm', 'init'], check=True, env={**os.environ, **env})
            tools = Path(__file__).resolve().parent.parent / 'tools' / 'make_profile.py'
            out = subprocess.run([sys.executable, str(tools), '--identity', 'gen', '--path', str(root)],
                                 capture_output=True, text=True, check=True)
            profile = json.loads(out.stdout)
            head = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'],
                                  capture_output=True, text=True, check=True).stdout.strip()
            module = runpy.run_path(str(Path(__file__).resolve().parent / 'shipwright_flow.py'))
            module['validate_profile'](profile, str(root.resolve()), head, 'gen')


if __name__ == '__main__':
    unittest.main()
