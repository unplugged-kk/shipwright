#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Offline telemetry contract tests; no collector or provider required."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from shipwright_telemetry import (execution_identity, outcome_rates, task_milestones,
                                  task_telemetry)


class TaskTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.task = {'id': 'demo.a', 'created': '2026-12-09T00:00:00Z',
                     'updated': '2026-12-09T00:00:10Z', 'state': 'COMPLETED', 'commit': 'a' * 40}
        self.mandate = {'repo': '/private/repo', 'plan_sha': 'b' * 64, 'approved': True}
        self.worker = {'id': '1' * 32, 'state': 'REVIEW_PENDING', 'role': 'Ship',
                       'started': 1796774401, 'finished': 1796774402,
                       'usage': {'input': 8, 'output': 3},
                       'cost': {'source': 'provider', 'currency': 'USD', 'amount': 0.25}}

    def export(self, workers=None):
        return task_telemetry(self.mandate, self.task, [self.worker] if workers is None else workers)

    def test_correlates_work_and_does_not_export_raw_paths_or_content(self):
        self.task['description'] = 'private-prompt-text'
        self.worker['worktree'] = {'path': '/private/worktree'}
        self.worker['reason'] = 'private-provider-response'
        self.worker['tool_execution_count'] = 2
        data = self.export()
        spans = data['traces']['resourceSpans'][0]['scopeSpans'][0]['spans']
        records = data['logs']['resourceLogs'][0]['scopeLogs'][0]['logRecords']
        self.assertEqual(len(spans), 2)
        self.assertEqual(spans[1]['parentSpanId'], spans[0]['spanId'])
        self.assertEqual(records[1]['traceId'], spans[0]['traceId'])
        self.assertEqual(spans[1], self.export()['traces']['resourceSpans'][0]['scopeSpans'][0]['spans'][1])
        encoded = json.dumps(data, allow_nan=False)
        for secret in ('private-prompt-text', '/private/repo', '/private/worktree', 'private-provider-response'):
            self.assertNotIn(secret, encoded)
        self.assertIn('provider', encoded)
        self.assertIn('0.25', encoded)
        self.assertIn('pi.tool_execution_count', encoded)

    def test_projects_only_relevant_state_transitions_and_keeps_empty_rates_unknown(self):
        def event(kind, ident, **detail):
            return {'kind': kind, 'task_id': ident, 'detail': json.dumps(detail), 'ts': self.task['created']}

        self.task['mandate'] = 'demo'
        events = [event('flow.mandate', 'demo', private='not exported'),
                  event('flow.plan-approved', 'demo'), event('flow.tests-authorized', 'demo.b'),
                  event('flow.task', 'demo.a', state='RECOVERY_REQUIRED'),
                  event('flow.pr-health', 'demo.a', observation={'state': 'GREEN'}),
                  event('flow.task', 'demo.a', state='RECOVERY_REQUIRED'),
                  event('flow.worker', 'w1', task='demo.a', role='Reviewer', verification='LAUNCHED'),
                  event('flow.worker', 'w1', task='demo.a', role='Reviewer', verification='LAUNCHED',
                        termination='TERMINATION_ATTEMPTED'),
                  event('flow.worker', 'w1', task='demo.a', role='Reviewer', verification='LAUNCHED',
                        termination='TERMINATION_ATTEMPTED'),
                  event('flow.custody', 'other', worker='other', task='demo.a', state='held'),
                  event('flow.custody', 'w1', worker='w1', task='demo.b', state='held'),
                  event('flow.custody', 'w1', worker='w1', task='demo.a', state='held'),
                  event('flow.custody', 'w1', worker='w1', task='demo.a', state='released'),
                  event('flow.tests-authorized', 'demo.a'),
                  event('flow.task', 'demo.a', state='COMPLETED')]
        self.assertEqual([name for name, _ in task_milestones(events, self.task)],
                         ['plan.created', 'plan.approved', 'recovery.required', 'delivery.pr_healthy',
                          'tests.launched', 'cancel.termination_attempted', 'custody.held', 'custody.released',
                          'tests.authorized', 'delivery.completed'])
        self.assertIsNone(outcome_rates({}, {}, 0)['task_success']['rate'])
        self.task['attempt'] = 1
        rates = outcome_rates({'demo.a': self.task}, {self.worker['id']: self.worker}, 1)
        self.assertEqual(rates['task_success'], {'count': 1, 'total': 1, 'rate': 1})
        self.assertEqual(rates['unknown_cost']['rate'], 1)
        self.assertIsNone(rates['review_rejection']['rate'])

    def test_projects_cancellation_pr_and_verification_stages_without_new_state(self):
        def event(kind, ident, **detail):
            return {'kind': kind, 'task_id': ident, 'detail': json.dumps(detail), 'ts': self.task['created']}

        self.task['mandate'] = 'demo'
        self.worker.update(role='Reviewer', state='CANCELLED', termination='CANCELLED', verification_seconds=1.25,
                           execution=execution_identity('c' * 32, self.worker['id'], 'reviewer'))
        events = [event('flow.worker', self.worker['id'], task='demo.other', termination='CANCELLED'),
                  event('flow.worker', self.worker['id'], task='demo.a', termination='CANCEL_REQUESTED'),
                  event('flow.worker', self.worker['id'], task='demo.a', termination='TERMINATION_ATTEMPTED'),
                  event('flow.worker', self.worker['id'], task='demo.a', termination='CANCELLED'),
                  event('flow.pr-monitor', 'demo.a', serial=1, enabled=True, binding='b' * 24),
                  event('flow.pr-health', 'demo.a', serial=1, binding='b' * 24,
                        observation={'state': 'GREEN'}),
                  event('flow.pr', 'demo.a', url='https://github.com/o/r/pull/1', head='a' * 40)]
        self.assertEqual([name for name, _ in task_milestones(events, self.task)],
                         ['cancel.requested', 'cancel.termination_attempted', 'cancel.cancelled',
                          'delivery.pr_monitor_enabled', 'delivery.pr_healthy', 'delivery.pr_recorded'])
        data = self.export()
        records = data['logs']['resourceLogs'][0]['scopeLogs'][0]['logRecords']
        bodies = [row['body']['stringValue'] for row in records]
        self.assertIn('pi.verification.completed', bodies)
        verification = records[bodies.index('pi.verification.completed')]
        attrs = {item['key']: next(iter(item['value'].values())) for item in verification['attributes']}
        self.assertEqual(attrs['pi.verification.seconds'], 1.25)
        self.assertEqual(attrs['pi.verification.stage.id'],
                         execution_identity('c' * 32, self.worker['id'], 'reviewer')['stage_ids']['verification'])

    def test_malformed_or_missing_receipt_never_becomes_zero_or_a_completed_span(self):
        self.task['state'] = 'RECOVERY_REQUIRED'
        self.worker.update(state='RECOVERY_REQUIRED', finished=True, tool_execution_count=-1,
                           cost={'source': 'estimated', 'currency': 'USD', 'amount': 0.25},
                           usage={'input': True})
        data = self.export()
        self.assertEqual(data['traces']['resourceSpans'][0]['scopeSpans'][0]['spans'], [])
        encoded = json.dumps(data, allow_nan=False)
        for name in ('gen_ai.usage.input_tokens', 'pi.cost.usd', 'pi.tool_execution_count'):
            self.assertNotIn(name, encoded)
        self.assertIn('pi.cost.known', encoded)
        self.assertIn('RECOVERY_REQUIRED', encoded)


class TelemetryCLITests(unittest.TestCase):
    def test_trace_has_stable_correlation_and_does_not_change_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, store = root / 'repo', root / 'store'
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Fixture', '-c',
                            'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture', '--allow-empty'],
                           check=True)
            plan = root / 'plan.json'
            plan.write_text(json.dumps({'title': 'private plan title', 'concurrency': 1, 'tasks': [
                {'id': 'a', 'description': 'private task description', 'acceptance': ['valid'],
                 'dependencies': [], 'scope': ['notes.txt'], 'tests': [['true']],
                 'max_attempts': 2, 'timeout': 10}]}))
            cli = Path(__file__).with_name('shipwright')

            def call(*args):
                return subprocess.run([sys.executable, str(cli), '--store', str(store), *args],
                                      capture_output=True, text=True, check=True, timeout=10).stdout

            call('init')
            head = subprocess.run(['git', '-C', str(repo), 'rev-parse', 'HEAD'],
                                  capture_output=True, text=True, check=True).stdout.strip()
            facts = ('languages', 'build', 'test', 'ci', 'toolchain', 'security', 'operational')
            profile = {'version': 1, 'identity': 'fixture', 'path': str(repo.resolve()),
                       'default_branch': 'main', 'observed_at': head, 'platform': 'ubuntu',
                       'languages': ['python'], 'build': {'command': 'true'}, 'test': {'command': 'true'},
                       'ci': {'required': ['make check']}, 'toolchain': {'python': '3'},
                       'security': {'secrets': 'none'}, 'operational': {'activation': 'none'},
                       'provenance': {fact: {'source': 'fixture', 'method': 'static-read', 'confidence': 'high'}
                                      for fact in facts}}
            profile_path = root / 'fixture.profile.json'
            profile_path.write_text(json.dumps(profile), encoding='utf-8')
            call('repo', 'add', 'fixture', str(repo), str(profile_path))
            created = json.loads(call('mandate', 'create', 'demo', str(repo), str(plan)))
            call('mandate', 'approve-plan', 'demo', created['plan_sha'])
            events = store / 'events.tsv'
            original = events.read_bytes()
            output = call('trace', 'demo.a')
            self.assertEqual(output, call('trace', 'demo.a'))
            self.assertIn('pi.plan.approved', output)
            self.assertNotIn('private task description', output)
            self.assertEqual(events.read_bytes(), original)
            rates = json.loads(call('metrics'))['rates']
            self.assertEqual(rates['task_success'], {'count': 0, 'total': 1, 'rate': 0})


class ContainmentTests(unittest.TestCase):
    def test_required_containment_refuses_before_initializing_or_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp, 'store')
            cli = Path(__file__).with_name('shipwright')
            for command in (('supervisor', 'run', 'demo'), ('mandate', 'propose', 'demo', tmp, 'objective')):
                with self.subTest(command=command):
                    run = subprocess.run([sys.executable, str(cli), '--store', str(store),
                                          '--require-containment', *command, '--allow-model-calls'],
                                         capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(run.returncode, 0)
                    self.assertIn('required OS containment is unavailable', run.stderr)
                    self.assertFalse(store.exists())


if __name__ == '__main__':
    unittest.main()
