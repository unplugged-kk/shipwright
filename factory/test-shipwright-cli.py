#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""M1b: one canonical control surface, with the manual tracker kept compatible.

Every `factory` verb is a translation of an operation that already exists, so the
equivalence tests compare real command output on two copies of the same store.
"""
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).with_name('shipwright')
MODULE = runpy.run_path(str(CLI))
TABLE = MODULE['FACTORY_COMMANDS']
VERBS = MODULE['FACTORY_VERBS']
DEPRECATED = MODULE['DEPRECATED_COMMANDS']


def register_profile(store, repo, ident='fixture'):
    """Register a repository with a minimal valid profile (M2 registry fixture)."""
    import subprocess as _sp
    head = _sp.run(['git', '-C', str(repo), 'rev-parse', 'HEAD'], capture_output=True, text=True,
                   check=True).stdout.strip()
    profile = {'version': 1, 'identity': ident, 'path': str(Path(repo).resolve()),
               'default_branch': 'main', 'observed_at': head, 'platform': 'ubuntu',
               'languages': ['python'], 'build': {'command': 'true'}, 'test': {'command': 'true'},
               'ci': {'required': ['make check']}, 'toolchain': {'python': '3'},
               'security': {'secrets': 'none'}, 'operational': {'activation': 'none'},
               'provenance': {fact: {'source': 'fixture', 'method': 'static-read', 'confidence': 'high'}
                              for fact in ('languages', 'build', 'test', 'ci', 'toolchain',
                                           'security', 'operational')}}
    path = Path(store.root).parent / f'{ident}.profile.json'
    path.write_text(json.dumps(profile))
    return flow.add_repo(store, ident, str(repo), str(path))


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='pi-cli-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / 'repo'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(self.repo)], check=True)
        self.git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'base')
        self.plan = self.tmp / 'plan.json'
        self.plan.write_text(json.dumps({'title': 'T', 'concurrency': 1, 'tasks': [
            {'id': 'a', 'description': 'd', 'acceptance': ['x'], 'dependencies': [],
             'scope': ['src'], 'tests': [['true']], 'max_attempts': 2, 'timeout': 30}]}))

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], capture_output=True, text=True)

    def run_cli(self, store, *args, env=None, cwd=None):
        merged = {**os.environ, 'SHIPWRIGHT_NO_DEPRECATION': '', **(env or {})}
        return subprocess.run([sys.executable, str(CLI), '--store', str(store), *args],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(cwd or self.tmp), env=merged)

    def prepared(self, actions, name='store'):
        """Run setup argv lists against one store and return its path."""
        store = self.tmp / name
        self.run_cli(store, 'init')
        self.register(store)
        for action in actions:
            run = self.run_cli(store, *action)
            self.assertEqual(run.returncode, 0, (action, run.stdout, run.stderr))
        return store

    def register(self, store):
        head = self.git('rev-parse', 'HEAD').stdout.strip()
        profile = {'version': 1, 'identity': 'fixture', 'path': str(self.repo.resolve()),
                   'default_branch': 'main', 'observed_at': head, 'platform': 'ubuntu',
                   'languages': ['python'], 'build': {'command': 'true'}, 'test': {'command': 'true'},
                   'ci': {'required': ['make check']}, 'toolchain': {'python': '3'},
                   'security': {'secrets': 'none'}, 'operational': {'activation': 'none'},
                   'provenance': {fact: {'source': 'fixture', 'method': 'static-read', 'confidence': 'high'}
                                  for fact in ('languages', 'build', 'test', 'ci', 'toolchain',
                                               'security', 'operational')}}
        path = self.tmp / 'fixture.profile.json'
        path.write_text(json.dumps(profile))
        run = self.run_cli(store, 'repo', 'add', 'fixture', str(self.repo), str(path))
        self.assertEqual(run.returncode, 0, run.stderr)

    def mandate(self):
        return ('mandate', 'create', 'demo', str(self.repo), str(self.plan))

    def mandated(self):
        return self.prepared([self.mandate()], 'mandate')

    def approved(self):
        store = self.mandated()
        sha = json.loads(self.run_cli(store, 'mandate', 'show', 'demo').stdout)['plan_sha']
        self.run_cli(store, 'mandate', 'approve-plan', 'demo', sha)
        return store


# Per-verb arguments, so a verb added to the table without a case fails this suite.
CASES = {
    ('repo', 'add'): ([], ('second', str('REPO'), 'PROFILE')),
    ('repo', 'refresh'): ([], ('absent', 'PROFILE')),
    ('repo', 'list'): ([], ()),
    ('repo', 'show'): ([], ('fixture',)),
    ('plan', 'create'): ([], ('demo', str('REPO'), 'PLAN')),
    ('plan', 'propose'): ([], ('demo', str('REPO'), 'objective')),
    ('plan', 'show'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo',)),
    ('plan', 'approve'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN'),
                           ('mandate', 'approve-plan', 'demo', 'SHA')], ('demo', 'SHA')),
    ('run', 'once'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN'),
                       ('mandate', 'approve-plan', 'demo', 'SHA')], ('demo',)),
    ('run', 'watch'): ([], ('--seconds', '0')),
    ('run', 'recover'): ([], ()),
    ('run', 'reconcile'): ([], ()),
    ('run', 'progress'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a',)),
    ('run', 'wait-open'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')],
                           ('demo.a', 'human-decision', 'subject', 'owner', 'resolver', 'condition', 'missing')),
    ('run', 'wait-resolve'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')],
                              ('demo.a', '0' * 32, '1', 'resolver', 'missing')),
    ('run', 'wait-transfer'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')],
                               ('demo.a', '0' * 32, '1', 'resolver', 'owner', 'new-resolver')),
    ('run', 'cancel'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a',)),
    ('run', 'retry'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a',)),
    ('worker', 'list'): ([], ()),
    ('worker', 'show'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a',)),
    ('worker', 'confirm-stopped'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a', '0' * 32, '--evidence', 'EVIDENCE')),
    ('verify', 'authorize'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a', 'a' * 40)),
    ('deliver', 'prepare'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a',)),
    ('deliver', 'approve'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a', 'a' * 40)),
    ('deliver', 'record'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a', 'o/r', '1')),
    ('deliver', 'monitor'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a', 'enable')),
    ('deliver', 'status'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a',)),
    ('inspect', 'status'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ()),
    ('inspect', 'metrics'): ([], ()),
    ('inspect', 'costs'): ([], ()),
    ('inspect', 'trace'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a',)),
    ('inspect', 'brief'): ([('mandate', 'create', 'demo', 'REPO', 'PLAN')], ('demo.a',)),
}


EXPECTED = {
    ('repo', 'add'): 1, ('repo', 'refresh'): 1, ('repo', 'list'): 0, ('repo', 'show'): 0,
    ('plan', 'create'): 0, ('plan', 'propose'): 1, ('plan', 'show'): 0, ('plan', 'approve'): 0,
    ('run', 'once'): 1, ('run', 'watch'): 1, ('run', 'recover'): 0, ('run', 'reconcile'): 0, ('run', 'progress'): 0,
    ('run', 'cancel'): 0, ('run', 'retry'): 1, ('run', 'wait-open'): 1,
    ('run', 'wait-resolve'): 1, ('run', 'wait-transfer'): 1,
    ('worker', 'list'): 0, ('worker', 'show'): 1, ('worker', 'confirm-stopped'): 1,
    ('verify', 'authorize'): 1,
    ('deliver', 'prepare'): 1, ('deliver', 'approve'): 1, ('deliver', 'record'): 1,
    ('deliver', 'status'): 1, ('deliver', 'monitor'): 1,
    ('inspect', 'status'): 0, ('inspect', 'metrics'): 0, ('inspect', 'costs'): 0,
    ('inspect', 'trace'): 0, ('inspect', 'brief'): 1,
}


class TranslationTests(Fixture):
    def resolve(self, store, tokens):
        out = []
        for token in tokens:
            if token == 'PLAN':
                out.append(str(self.plan))
            elif token == 'REPO':
                out.append(str(self.repo))
            elif token == 'PROFILE':
                out.append(str(self.tmp / 'fixture.profile.json'))
            elif token == 'EVIDENCE':
                slip = self.tmp / 'custody-inspection.txt'
                slip.write_text('operator inspection: no writer, no session member, group empty\n')
                out.append(str(slip))
            elif token == 'SHA':
                shown = self.run_cli(store, 'mandate', 'show', 'demo')
                self.assertEqual(shown.returncode, 0, shown.stderr)
                out.append(json.loads(shown.stdout)['plan_sha'])
            else:
                out.append(token)
        return out

    def build(self, actions, args, name='base'):
        base = self.tmp / name
        if base.exists():
            shutil.rmtree(base)
        self.assertEqual(self.run_cli(base, 'init').returncode, 0)
        self.register(base)
        for action in actions:
            run = self.run_cli(base, *self.resolve(base, action))
            self.assertEqual(run.returncode, 0, (action, run.stdout, run.stderr))
        return base, self.resolve(base, args)

    def test_every_canonical_verb_matches_its_underlying_operation(self):
        self.assertEqual(set(CASES), set(TABLE), 'every factory verb needs a case')
        self.assertEqual(set(EXPECTED), set(TABLE), 'every factory verb needs an expected exit code')
        for (group, verb), (actions, args) in CASES.items():
            with self.subTest(verb=f'{group} {verb}'):
                base, extra = self.build(actions, args, f'base-{group}-{verb}')
                results = []
                for name, argv in (('canonical', ('factory', group, verb, *extra)),
                                   ('legacy', (*TABLE[(group, verb)], *extra))):
                    copy = self.tmp / f'case-{name}'
                    if copy.exists():
                        shutil.rmtree(copy)
                    shutil.copytree(base, copy)
                    run = self.run_cli(copy, *argv)
                    normalised = [run.returncode,
                                  run.stdout.replace(str(copy), '<store>').replace(str(base), '<store>'),
                                  run.stderr.replace(str(copy), '<store>').replace(str(base), '<store>')]
                    results.append(normalised)
                self.assertEqual(results[0], results[1], f'{group} {verb} diverged from {TABLE[(group, verb)]}')
                # Equality alone would also hold for two identical failures.
                self.assertEqual(results[0][0], EXPECTED[(group, verb)],
                                 f'{group} {verb} no longer behaves as recorded')

    def test_the_word_factory_as_data_is_never_treated_as_the_command(self):
        store = self.prepared([], 'data')
        plan_named_factory = self.tmp / 'factory'
        plan_named_factory.write_text(self.plan.read_text())
        run = self.run_cli(store, 'task', 'create', 'factory')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('factory', self.run_cli(store, 'task', 'list').stdout)
        created = self.run_cli(store, 'mandate', 'create', 'factory', str(self.repo), str(plan_named_factory))
        self.assertEqual(created.returncode, 0, created.stderr)
        shown = self.run_cli(store, 'mandate', 'show', 'factory')
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertEqual(json.loads(shown.stdout)['plan']['title'], 'T')
        store_named_factory = self.tmp / 'store-named-factory'
        self.assertEqual(self.run_cli(store_named_factory, 'init').returncode, 0)
        self.assertEqual(self.run_cli(store, 'factory', 'inspect', 'status').returncode, 0)

    def test_a_leading_store_value_named_factory_is_not_the_command(self):
        # Absolute paths never equal the literal word, so pass the relative value that
        # does: this is the only form that could be mistaken for the subcommand.
        for flag in ('--store', '--sto'):
            with self.subTest(flag=flag):
                target = self.tmp / f'rel-{flag.strip("-")}' / 'factory'
                target.parent.mkdir(exist_ok=True)
                run = subprocess.run([sys.executable, str(CLI), flag, 'factory', 'init'],
                                     cwd=str(target.parent), capture_output=True, text=True, timeout=120)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertTrue((target / 'events.tsv').exists(), run.stdout)
                made = subprocess.run([sys.executable, str(CLI), flag, 'factory', 'task', 'create', 'x'],
                                      cwd=str(target.parent), capture_output=True, text=True, timeout=120,
                                      env={**os.environ, 'SHIPWRIGHT_NO_DEPRECATION': '1'})
                self.assertEqual(made.returncode, 0, made.stderr)

    def test_canonical_invocations_never_warn_about_deprecation(self):
        store = self.mandated()
        for argv in (('factory', 'inspect', 'status'), ('factory', 'worker', 'list'),
                     ('factory', 'plan', 'show', 'demo')):
            with self.subTest(argv=argv):
                self.assertNotIn('deprecated', self.run_cli(store, *argv).stderr)

    def test_unknown_group_and_verb_refuse_before_touching_the_store(self):
        store = self.tmp / 'absent'
        for argv in (('factory', 'nonsense', 'list'), ('factory', 'plan', 'nonsense')):
            with self.subTest(argv=argv):
                run = self.run_cli(store, *argv)
                self.assertEqual(run.returncode, 2)
                self.assertIn('unknown', run.stderr)
                self.assertNotIn('Traceback', run.stderr)
                self.assertFalse(store.exists(), 'a refusal created the store')

    def test_a_global_option_after_the_group_is_reported_as_such(self):
        store = self.prepared([], 'opt')
        run = self.run_cli(store, 'factory', '--store', str(store), 'plan', 'show', 'demo')
        self.assertEqual(run.returncode, 2)
        self.assertIn('global options must precede', run.stderr)
        self.assertNotIn('Traceback', run.stderr)

    def test_deprecation_switch_treats_zero_and_false_as_off(self):
        store = self.prepared([], 'switch')
        for value, warns in (('1', False), ('true', False), ('0', True), ('false', True), ('', True)):
            with self.subTest(value=value):
                run = self.run_cli(store, 'status', env={'SHIPWRIGHT_NO_DEPRECATION': value})
                self.assertEqual('deprecated' in run.stderr, warns, run.stderr)

    def test_help_works_for_the_group_and_every_verb(self):
        self.assertEqual(self.run_cli(self.tmp / 'x', 'factory', '--help').returncode, 0)
        for group, verbs in VERBS.items():
            self.assertEqual(self.run_cli(self.tmp / 'x', 'factory', group, '--help').returncode, 0)
            for verb in verbs.split():
                with self.subTest(verb=f'{group} {verb}'):
                    run = self.run_cli(self.tmp / 'x', 'factory', group, verb, '--help')
                    self.assertEqual(run.returncode, 0, run.stderr)


class CompatibilityTests(Fixture):
    def test_manual_tracker_keeps_its_behaviour_and_exit_codes(self):
        store = self.prepared([], 'legacy')
        created = self.run_cli(store, 'task', 'create', 'Manual task')
        self.assertEqual(created.returncode, 0, created.stderr)
        task_id = created.stdout.split()[0]
        self.assertEqual(self.run_cli(store, 'task', 'show', task_id).returncode, 0)
        self.assertEqual(self.run_cli(store, 'task', 'list').returncode, 0)
        self.assertEqual(self.run_cli(store, 'status').returncode, 0)
        self.assertEqual(self.run_cli(store, 'report', '--json').returncode, 0)
        self.assertEqual(self.run_cli(store, 'task', 'set', task_id, 'TRIAGED').returncode, 0)
        illegal = self.run_cli(store, 'task', 'set', task_id, 'COMPLETED')
        self.assertEqual(illegal.returncode, 1, illegal.stderr)
        self.assertIn('illegal transition', illegal.stderr)
        self.assertIn('deprecated', illegal.stderr)

    def test_each_deprecated_command_warns_once_with_its_replacement(self):
        store = self.prepared([], 'warn')
        self.run_cli(store, 'task', 'create', 'T')
        invocations = {'task': ('task', 'list'), 'approve': ('approve', 'missing'),
                       'reject': ('reject', 'missing'), 'report': ('report',),
                       'status': ('status',)}
        self.assertEqual(set(invocations), set(DEPRECATED))
        for name, argv in invocations.items():
            with self.subTest(command=name):
                quiet = self.run_cli(store, *argv, env={'SHIPWRIGHT_NO_DEPRECATION': '1'})
                loud = self.run_cli(store, *argv, env={'SHIPWRIGHT_NO_DEPRECATION': ''})
                self.assertEqual(loud.returncode, quiet.returncode)
                self.assertEqual(loud.stdout, quiet.stdout)
                lines = [line for line in loud.stderr.splitlines() if 'deprecated' in line]
                self.assertEqual(len(lines), 1, loud.stderr)
                self.assertIn('factory', lines[0])

    def test_read_only_inspection_does_not_write_the_journal(self):
        store = self.mandated()
        journal = store / 'events.tsv'
        before = journal.read_bytes()
        for argv in (('factory', 'inspect', 'status'), ('factory', 'inspect', 'metrics'),
                     ('factory', 'inspect', 'costs'), ('factory', 'worker', 'list'),
                     ('factory', 'plan', 'show', 'demo'), ('factory', 'inspect', 'trace', 'demo.a')):
            with self.subTest(argv=argv):
                run = self.run_cli(store, *argv)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(journal.read_bytes(), before, f'{argv} wrote to the journal')

    def test_gated_operations_still_refuse_through_the_canonical_surface(self):
        store = self.mandated()
        wrong = 'b' * 40
        canonical = self.run_cli(store, 'factory', 'deliver', 'approve', 'demo.a', wrong)
        legacy = self.run_cli(store, 'supervisor', 'approve-delivery', 'demo.a', wrong)
        self.assertEqual(canonical.returncode, legacy.returncode)
        self.assertEqual(canonical.returncode, 1)
        self.assertEqual(canonical.stderr, legacy.stderr)
        self.assertEqual(canonical.stdout, legacy.stdout)
        self.assertEqual(self.run_cli(store, 'factory', 'run', 'once', 'demo').returncode, 1,
                         'a supervisor run without --allow-model-calls must refuse')


if __name__ == '__main__':
    unittest.main()
