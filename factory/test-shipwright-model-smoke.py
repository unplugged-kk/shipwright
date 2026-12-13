#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Opt-in exact-route smoke test. Never called by ordinary CI."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from shipwright_worker import route

CLI = Path(__file__).with_name('shipwright').resolve()


def main():
    if os.environ.get('SHIPWRIGHT_LIVE_SMOKE') != 'accept-unmetered':
        print('SKIP: model calls not authorized. Set SHIPWRIGHT_LIVE_SMOKE=accept-unmetered only if you accept paid calls without a cost cap.')
        return 0
    print('Model-backed smoke: bounded stages, no enforced monetary or token cap, no provider fallback.', flush=True)
    pi = shutil.which(os.environ.get('SHIPWRIGHT_PI_BIN', 'pi'))
    if not pi:
        print('SKIP: Pi executable unavailable')
        return 0
    routes = {route('scout'), route('ship'), route('planner'), route('reviewer', high_risk=True)}
    with tempfile.TemporaryDirectory(prefix='factory-live-smoke-') as directory:
        root = Path(directory).resolve()
        for provider, model in sorted(routes):
            try:
                valid = subprocess.run([pi, '--offline', '--no-approve', 'auth', 'check', '--no-refresh',
                                        '--provider', provider, '--model', model], cwd=root, timeout=15,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            except subprocess.TimeoutExpired:
                print(f'SKIP: local authorization check timed out for {provider}/{model}')
                return 0
            if valid.returncode != 0:
                print(f'SKIP: Pi did not report ready for {provider}/{model} (local check exit {valid.returncode})')
                return 0
        repo, store = root / 'repo', root / 'store'
        env = {**os.environ, 'SHIPWRIGHT_RUNTIME': str(root / 'runtime')}

        def command(*args):
            proc = subprocess.run(args, cwd=root, env=env, capture_output=True, check=False, timeout=240)
            if proc.returncode != 0:
                raise RuntimeError(f'disposable smoke stage failed (exit {proc.returncode}); raw model output not shown')
            return proc.stdout

        def factory(*args):
            return json.loads(command(sys.executable, str(CLI), '--store', str(store), *args))

        command('git', 'init', '-q', '-b', 'main', str(repo))
        (repo / 'greeting.txt').write_text('hello\n', encoding='utf-8')
        command('git', '-C', str(repo), 'add', 'greeting.txt')
        command('git', '-C', str(repo), '-c', 'user.name=Factory Smoke', '-c',
                'user.email=smoke@example.invalid', 'commit', '-qm', 'fixture')
        command(sys.executable, str(CLI), '--store', str(store), 'init')
        goal = root / 'goal.txt'
        goal.write_text('Determine how to change just greeting.txt from hello to goodbye. Draft one task, without running commands.', encoding='utf-8')
        proposal = factory('mandate', 'propose', 'draft', str(repo), str(goal), '--allow-model-calls', '--timeout', '60')
        if 'plan_sha' not in proposal:
            raise RuntimeError(f"configured Scout/Planner did not produce a valid draft: {proposal.get('state', 'unknown')}")
        # Exercise planning, but never authorize model-generated executable commands in the smoke.
        plan = root / 'approved-fixture.json'
        plan.write_text(json.dumps({'title': 'Greeting fixture', 'concurrency': 1, 'tasks': [{
            'id': 'greeting', 'description': 'Replace hello with goodbye in greeting.txt, retaining one newline.',
            'acceptance': ['greeting.txt contains exactly goodbye followed by one newline'], 'dependencies': [],
            'scope': ['greeting.txt'], 'tests': [[sys.executable, '-c',
                'from pathlib import Path; assert Path("greeting.txt").read_bytes() == b"goodbye\\n"']],
            'timeout': 60, 'max_attempts': 1,
        }]}), encoding='utf-8')
        approved = factory('mandate', 'create', 'smoke', str(repo), str(plan))
        factory('mandate', 'approve-plan', 'smoke', approved['plan_sha'])
        factory('supervisor', 'run', 'smoke', '--allow-model-calls')
        candidate = factory('mandate', 'show', 'smoke')['tasks']['smoke.greeting']
        if candidate['state'] != 'REVIEW_PENDING':
            raise RuntimeError(f"model-backed Ship did not produce a candidate: {candidate['state']}")
        factory('supervisor', 'authorize-tests', 'smoke.greeting', candidate['commit'])
        factory('supervisor', 'run', 'smoke', '--allow-model-calls')
        task = factory('mandate', 'show', 'smoke')['tasks']['smoke.greeting']
        if task['state'] != 'DELIVERY_READY':
            raise RuntimeError(f"model-backed delivery is not ready: {task['state']}")
        assert task['commit'] == task['evidence']['commit'] == task['review']['commit']
        assert task['author'] != task['reviewer']
        notices = factory('supervisor', 'reconcile')
        # Each supervisor invocation also reconciles receipts from an earlier stage.
        assert len(notices['handled']) == 1
        assert factory('supervisor', 'approve-delivery', 'smoke.greeting', task['commit'])['state'] == 'COMPLETED'
        assert (repo / 'greeting.txt').read_text() == 'hello\n'
        assert (Path(task['worktree']['path']) / 'greeting.txt').read_text() == 'goodbye\n'
        print('PASS: disposable model-backed planning, Ship, tests, independent review and delivery gate')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (RuntimeError, subprocess.TimeoutExpired, AssertionError) as exc:
        print(f'Model-backed smoke failed: {exc}', file=sys.stderr)
        sys.exit(1)
