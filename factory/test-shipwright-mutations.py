#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Verify targeted contract tests kill specific guard mutations in disposable copies."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
MUTANTS = [
    ('duplicate ownership', 'flow', "if task['mandate'] != mandate_id or pending_waits(task):",
     "if task['mandate'] != mandate_id or pending_waits(task):\n                continue\n            if task['state'] == 'DISPATCHED':\n                return mandate, task, workers[task['worker']]", 'scheduler', 'concurrent_supervisors'),
    ('dependency ordering', 'flow', "any(dep != 'COMPLETED' for dep in deps)", 'False',
     'scheduler', 'restart_and_backoff'),
    ('role tools', 'harness', "'--no-tools', '--no-mcp'", "'--no-mcp'", 'workers', 'worker_launches_with_no_tools'),
    ('exact ack', 'flow', "store.append_event('inbox.ack', task['id'], ident)",
     "store.append_event('inbox.ack', task['id'], 'forged')", 'scheduler', 'defers_forgery'),
    ('recovery idempotency', 'flow', "ATTEMPT_STATES - {'RECOVERY_REQUIRED'}", 'ATTEMPT_STATES',
     'scheduler', 'journal_crash'),
    ('evidence SHA', 'flow', "delivery_gate(evidence, review, task['commit'])['ready']", 'True',
     'scheduler', 'commit_shift_after_review'),
    ('reviewer independence', 'worker', 'if reviewer_id == author_worker_id:', 'if False:',
     'workers', 'self_review_is_refused'),
    ('delivery gate', 'flow', "elif args.action == 'approve-delivery' and task['state'] == 'DELIVERY_READY':",
     "elif args.action in {'approve-delivery', 'delivery-status'} and task['state'] == 'DELIVERY_READY':",
     'scheduler', 'ship_and_review_checkouts'),
]


def run(directory, group, name):
    return subprocess.run([sys.executable, f'test-shipwright-{group}.py', '-k', name], cwd=directory,
                          capture_output=True, text=True, timeout=90)


def main():
    wanted = ('shipwright', 'shipwright_routes.json',
              'test-shipwright-scheduler.py', 'test-shipwright-workers.py')
    with tempfile.TemporaryDirectory(prefix='shipwright-mutation-') as tmp:
        directory = Path(tmp)
        for source in (*map(ROOT.joinpath, wanted), *ROOT.glob('shipwright_*.py')):
            shutil.copy2(source, directory / source.name)
        for label, module, old, new, group, name in MUTANTS:
            baseline = run(directory, group, name)
            if baseline.returncode != 0 or 'Ran 0 tests' in baseline.stderr:
                print(baseline.stderr, file=sys.stderr)
                raise SystemExit(f'baseline broken for {label}')
            path = directory / f'shipwright_{module}.py'
            original = path.read_text()
            if original.count(old) != 1:
                raise SystemExit(f'mutation anchor changed for {label}')
            path.write_text(original.replace(old, new))
            try:
                result = run(directory, group, name)
            finally:
                path.write_text(original)
            if result.returncode == 0 or 'FAILED (failures=' not in result.stderr:
                print(result.stderr, file=sys.stderr)
                raise SystemExit(f'mutation not caught by a behavioral assertion: {label}')
            print(f'PASS: killed {label} mutation')


if __name__ == '__main__':
    main()
