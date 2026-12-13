# SPDX-License-Identifier: Apache-2.0
"""Bounded supervisor commands over the factory's existing journal and lock."""
from __future__ import annotations

import getpass
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath

from shipwright_progress import POSSIBLE_STALL, PROGRESS_OBSERVED, PROGRESS_UNKNOWN
from shipwright_security import GitRefused, git_run
from shipwright_telemetry import execution_identity, identifier, seconds, task_trace, valid_execution


class FlowError(ValueError):
    pass


class GitSecurityRefusal(FlowError):
    """A factory Git security boundary refusal, surfaced as a typed flow error.

    Distinct from a generic FlowError so settlement can record the security reason
    and keep the `git_configuration_refused` outcome instead of losing it in the
    generic prerequisite handler.
    """


ID = re.compile(r'[a-z0-9][a-z0-9-]{0,30}\Z')
SHA = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})\Z')
WORKER = re.compile(r'[0-9a-f]{32}\Z')
ATTEMPT_STATES = {'DISPATCHED', 'RUNNING', 'REVIEWING', 'CANCEL_REQUESTED', 'RECOVERY_REQUIRED'}
TRANSITIONS = {
    'CREATED': {'DISPATCHED', 'BLOCKED', 'CANCELLED'},
    'DISPATCHED': {'RUNNING', 'BLOCKED', 'FAILED', 'RETRY_PENDING', 'CANCEL_REQUESTED', 'RECOVERY_REQUIRED'},
    'RUNNING': {'REVIEW_PENDING', 'BLOCKED', 'FAILED', 'RETRY_PENDING', 'CANCEL_REQUESTED', 'RECOVERY_REQUIRED'},
    'REVIEW_PENDING': {'REVIEWING', 'BLOCKED', 'CANCELLED'},
    'REVIEWING': {'FAILED', 'BLOCKED', 'RETRY_PENDING', 'REVIEW_PENDING', 'DELIVERY_READY', 'CANCEL_REQUESTED', 'RECOVERY_REQUIRED'},
    'DELIVERY_READY': {'COMPLETED', 'STALE', 'CANCELLED'},
    'RETRY_PENDING': {'DISPATCHED', 'BLOCKED', 'CANCELLED'},
    'CANCEL_REQUESTED': {'CANCELLED', 'RECOVERY_REQUIRED'},
    'RECOVERY_REQUIRED': {'CANCELLED', 'REVIEW_PENDING', 'RETRY_PENDING'},
    'FAILED': set(), 'BLOCKED': {'RETRY_PENDING', 'CANCELLED'}, 'COMPLETED': {'STALE'}, 'STALE': set(), 'CANCELLED': set(),
}
MAX_ACTIVE = 4
MAX_RECORD = 96_000
MAX_EPOCH_SECOND = 253_402_300_799  # 9999-12-31T23:59:59Z
TOKEN_FIELDS = ('input', 'output', 'cache_read', 'cache_write', 'total_tokens')
MAX_REVIEW_DIFF = 160_000
BRIEF_RESERVE_BYTES = 8_000
MAX_BRIEF_BYTES = 48_000
TERMINATION_STATES = {'CANCEL_REQUESTED', 'TERMINATION_ATTEMPTED', 'CANCELLED', 'CANCEL_UNCONFIRMED',
                      'CANCELLED_BEFORE_LAUNCH'}
WAIT_TYPES = ('external-dependency', 'human-decision')
WAITABLE = {'CREATED', 'RETRY_PENDING', 'REVIEW_PENDING', 'BLOCKED'}


def require(condition, message):
    if not condition:
        raise FlowError(message)


def json_text(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def decode(raw):
    def pairs(items):
        out = dict(items)
        require(len(out) == len(items), 'duplicate JSON key')
        return out

    def nonfinite(_):
        raise FlowError('non-finite JSON number')

    def finite_float(raw):
        value = float(raw)
        require(math.isfinite(value), 'non-finite JSON number')
        return value

    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=nonfinite, parse_float=finite_float)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise FlowError('invalid JSON') from exc


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def bounded_text(text, bound):
    if not isinstance(text, str) or not text.strip() or '\x00' in text:
        return False
    try:
        return len(text.encode('utf-8')) <= bound
    except UnicodeError:
        return False


def validate_plan(plan):
    require(isinstance(plan, dict) and set(plan) == {'title', 'tasks', 'concurrency'}, 'invalid plan fields')
    require(bounded_text(plan['title'], 512), 'invalid mandate title')
    require(type(plan['concurrency']) is int and 1 <= plan['concurrency'] <= MAX_ACTIVE, 'invalid concurrency')
    nodes = plan['tasks']
    require(isinstance(nodes, list) and 1 <= len(nodes) <= 32, 'plan needs 1-32 tasks')
    graph = {}
    for node in nodes:
        require(isinstance(node, dict) and set(node) == {
            'id', 'description', 'acceptance', 'dependencies', 'scope', 'tests', 'max_attempts', 'timeout',
        }, 'invalid task fields')
        name = node['id']
        require(isinstance(name, str) and ID.fullmatch(name) and name not in graph, 'invalid or duplicate task ID')
        require(bounded_text(node['description'], 4096), 'invalid task description')
        for key, count, size in [('acceptance', 16, 512), ('scope', 32, 256), ('dependencies', 31, 31)]:
            items = node[key]
            require(isinstance(items, list) and (key == 'dependencies' or items) and len(items) <= count
                    and all(bounded_text(item, size) for item in items) and len(set(items)) == len(items),
                    f'invalid {key}')
        for entry in node['scope']:
            path = PurePosixPath(entry)
            require(not path.is_absolute() and entry not in {'.', '..'} and str(path) == entry
                    and not {'..', '.git'}.intersection(part.casefold() for part in path.parts)
                    and not any(ord(char) < 32 or char == '\\' for char in entry), 'unsafe scope path')
        tests = node['tests']
        require(isinstance(tests, list) and 1 <= len(tests) <= 8 and all(
            isinstance(argv, list) and 1 <= len(argv) <= 24 and all(bounded_text(a, 512) for a in argv)
            for argv in tests), 'invalid test argv')
        require(type(node['max_attempts']) is int and 1 <= node['max_attempts'] <= 3, 'invalid retry bound')
        require(type(node['timeout']) is int and 1 <= node['timeout'] <= 900, 'invalid runtime bound')
        graph[name] = node
    visited, visiting = set(), set()

    def visit(name):
        require(name not in visiting, 'dependency cycle')
        require(name in graph, 'unknown dependency')
        if name not in visited:
            visiting.add(name)
            for dep in graph[name]['dependencies']:
                visit(dep)
            visiting.remove(name)
            visited.add(name)

    for name in graph:
        visit(name)
    for name, node in graph.items():
        # A retry must be able to project this task inside the same budget it was
        # approved under; otherwise the plan could never be retried safely.
        projection = json_text({'objective': '', 'plan': {k: node[k] for k in
                                                         ('description', 'acceptance', 'scope', 'dependencies')}})
        require(len(projection) <= MAX_BRIEF_BYTES - BRIEF_RESERVE_BYTES,
                f'task {name} is too large to continue within the approved context budget')


CUSTODY_STATES = {'held', 'released'}
MAX_CUSTODY_EVIDENCE = 1_048_576


def operator_identity():
    """Who ran the local confirmation; the store is operator-trusted, so this is a label."""
    try:
        return getpass.getuser()[:120]
    except (KeyError, OSError):
        return 'local-operator'


def _bounded_file(path):
    target = Path(path)

    def fingerprint(info):
        return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    try:
        with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as source:
            info = os.fstat(source.fileno())
            require(stat.S_ISREG(info.st_mode), 'custody evidence must be a regular file')
            require(0 < info.st_size <= MAX_CUSTODY_EVIDENCE, 'custody evidence size is out of bounds')
            payload = source.read(MAX_CUSTODY_EVIDENCE + 1)
            require(len(payload) == info.st_size and fingerprint(info) == fingerprint(os.fstat(source.fileno()))
                    == fingerprint(target.lstat()), 'custody evidence changed while being read')
            return payload
    except (OSError, ValueError) as exc:
        raise FlowError(f'custody evidence is unreadable: {target}') from exc


def read_evidence(path):
    """The inspected artifact and its digest, optionally via `{"evidence", "sha256"}`."""
    payload = _bounded_file(path)
    try:
        slip = json.loads(payload)
    except ValueError:
        return payload, hashlib.sha256(payload).hexdigest()
    if not (isinstance(slip, dict) and set(slip) == {'evidence', 'sha256'}):
        return payload, hashlib.sha256(payload).hexdigest()
    require(re.fullmatch(r'[0-9a-f]{64}', str(slip['sha256'])),
            'custody evidence slip needs a sha256 digest')
    require(isinstance(slip['evidence'], str) and slip['evidence'], 'custody evidence slip needs a path')
    referenced = _bounded_file(Path(path).parent / slip['evidence'])
    digest = hashlib.sha256(referenced).hexdigest()
    require(digest == slip['sha256'], 'custody evidence digest does not match the recorded artifact')
    return referenced, digest


def custody_events(store, *, include_released=False):
    """Fold append-only custody events into the most recent state per execution."""
    holds = {}
    for row in store.events():
        if row['kind'] != 'flow.custody':
            continue
        record = decode(row['detail'])
        require(isinstance(record, dict) and record.get('state') in CUSTODY_STATES
                and WORKER.fullmatch(str(record.get('worker')))
                and Path(str(record.get('repo'))).is_absolute(), 'invalid custody record')
        key = (record['repo'], record['worker'])
        if record['state'] == 'held':
            holds[key] = record
        else:
            require(re.fullmatch(r'[0-9a-f]{64}', str(record.get('evidence_sha256')))
                    and isinstance(record.get('evidence'), str) and record['evidence']
                    and isinstance(record.get('operator'), str) and record['operator']
                    and type(record.get('resolved_at')) is int, 'invalid custody release record')
            if include_released:
                holds[key] = record
            else:
                holds.pop(key, None)
    return holds


def custody_holds(store, repo):
    return [record for (held_repo, _), record in custody_events(store).items() if held_repo == repo]


def repository_custody(store, repo):
    from shipwright_worker import custody

    held = [{'worker_id': record['worker'], 'journal': True, 'reason': record.get('reason')}
            for record in custody_holds(store, repo)]
    return held + [row for row in custody(repo) if row['worker_id'] not in {h['worker_id'] for h in held}]


def allocate_managed(store, repo, commit, worker_id):
    from shipwright_worker import allocate, WorkerRefusal

    with store.transaction():
        if repository_custody(store, repo):
            raise WorkerRefusal('repository custody is held; refusing worktree allocation')
        return allocate(repo, commit, worker_id, managed=True)


def record_hold(store, repo, worker, task, reason):
    """A hold is mirrored to the canonical marker first, then journaled.

    The marker is what every entry point reads - `allocate`, `run_worker` and the
    supervisor gates - so it must exist before the journal event commits. A crash
    between the two leaves a marker-only hold, which is releasable through
    `reconcile_custody`. Journal-first ordering would leave a window where a hold
    is invisible to the raw entry points, which is unsafe.
    """
    from shipwright_worker import boot_id as worker_boot, record_custody

    if any(record['worker'] == worker['id'] for record in custody_holds(store, repo)):
        return
    record_custody(repo, worker['id'], None, None, worker_boot())
    append(store, 'custody', worker['id'], {
        'state': 'held', 'repo': repo, 'worker': worker['id'],
        'task': task['id'] if task else None, 'role': worker.get('role'),
        'execution': worker.get('execution'), 'reason': str(reason)[:300],
        'recorded_at': int(time.time())})


def reconcile_custody(store, repo, worker, task):
    """Journal a `held` event for a marker that exists without one.

    A marker can outlive its journal event only through an interrupted legacy write.
    Reconstructing the journal record keeps the release path usable while preserving
    the conservative direction: the hold stays in force until an evidenced release.
    """
    from shipwright_worker import matching_custody_marker, WorkerRefusal

    record = custody_events(store, include_released=True).get((repo, worker['id']))
    if record is not None:
        return record
    try:
        marker = matching_custody_marker(repo, worker['id'])
    except WorkerRefusal as exc:
        raise FlowError(str(exc)) from exc
    require(marker is not None, 'confirm the exact recovery-required custody hold')
    append(store, 'custody', worker['id'], {
        'state': 'held', 'repo': repo, 'worker': worker['id'],
        'task': task['id'] if task else None, 'role': worker.get('role'),
        'execution': worker.get('execution'),
        'reason': 'reconciled from an on-disk marker with no journal event',
        'recorded_at': int(time.time())})
    return None


def exact_custody(store, repo, worker, task):
    from shipwright_worker import matching_custody_marker, WorkerRefusal

    record = custody_events(store, include_released=True).get((repo, worker['id']))
    require(record and record.get('task') == (task['id'] if task else None)
            and record.get('execution') == worker.get('execution'), 'confirm the exact recovery-required custody hold')
    try:
        # A missing marker is tolerated only after the exact journal hold exists:
        # a crash between journal commit and marker write must stay releasable.
        marker = matching_custody_marker(repo, worker['id'])
    except WorkerRefusal as exc:
        raise FlowError(str(exc)) from exc
    return record


def retain_custody_evidence(store, payload, digest):
    root = store.root / 'custody-evidence'
    artifact = root / digest
    try:
        root.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as handle:
            temp = Path(handle.name)
            try:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(temp, artifact)
            finally:
                temp.unlink(missing_ok=True)
        for directory in (root, store.root):
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError as exc:
        raise FlowError('cannot retain custody evidence') from exc
    require(hashlib.sha256(_bounded_file(artifact)).hexdigest() == digest,
            'retained custody evidence failed digest verification')
    return artifact


def release_custody(store, repo, worker, task, evidence, operator, *, retry=False):
    """Record an operator attestation only after its evidence is durably retained."""
    require(exact_custody(store, repo, worker, task)['state'] == 'held', 'custody is not held')
    payload, digest = read_evidence(evidence)
    require(len(payload) >= 32, 'custody evidence is too small to be an inspection record')
    artifact = retain_custody_evidence(store, payload, digest)
    append(store, 'custody', worker['id'], {
        'state': 'released', 'repo': repo, 'worker': worker['id'],
        'task': task['id'] if task else None, 'role': worker.get('role'),
        'execution': worker.get('execution'), 'reason': 'operator confirmed no live writer',
        'evidence': str(artifact.resolve()), 'evidence_sha256': digest,
        'operator': operator, 'resolved_at': int(time.time()), 'basis': 'operator-attested', 'retry': retry})
    return digest


def append(store, kind, ident, payload):
    detail = json_text({'v': 1, **payload})
    require(len(detail) <= MAX_RECORD, 'managed record exceeds limit')
    store.append_event('flow.' + kind, ident, detail)


def validate_worker_record(record, ident, tasks, mandates):
    error = 'invalid managed worker record'
    require(WORKER.fullmatch(ident)
            and all(isinstance(record.get(key), str) and record[key]
                    for key in ('mandate', 'role', 'provider', 'model', 'state'))
            and record['state'] in TRANSITIONS and record['mandate'] in mandates
            and type(record.get('started')) is int and 0 <= record['started'] <= MAX_EPOCH_SECOND
            and 'task' in record, error)
    task = record['task']
    role = record['role']
    common = {'BLOCKED', 'CANCELLED', 'RECOVERY_REQUIRED'}
    if task is None:
        require(role in {'Scout', 'Planner'}
                and record['state'] in common | {'DISPATCHED', 'RUNNING', 'COMPLETED'}
                and type(record.get('timeout')) is int and 1 <= record['timeout'] <= 900, error)
    else:
        require(isinstance(task, str) and task in tasks and tasks[task]['mandate'] == record['mandate']
                and role in {'Ship', 'Reviewer'}, error)
        common |= {'FAILED', 'CANCEL_REQUESTED', 'RETRY_PENDING', 'REVIEW_PENDING'}
        role_states = {'DISPATCHED', 'RUNNING'} if role == 'Ship' else {'REVIEWING', 'DELIVERY_READY'}
        require(record['state'] in common | role_states, error)
    if 'execution' in record:
        require(valid_execution(record['execution'], ident, role.lower()), error)
        mandate = mandates[record['mandate']]
        trace = task_trace(mandate, tasks[task]) if task is not None else identifier(
            mandate['repo'], record['mandate'], mandate['base'], mandate['objective_sha256'])
        require(record['execution']['trace_id'] == trace, 'execution trace does not match reservation')
    if 'finished' in record:
        require(type(record['finished']) is int and 0 <= record['finished'] <= MAX_EPOCH_SECOND, error)
    for key in ('driver_pid', 'pid'):
        if key in record:
            require(type(record[key]) is int and record[key] >= 0, error)
    if record.get('exit_code') is not None:
        require(type(record['exit_code']) is int, error)
    if 'quiescent' in record:
        require(type(record['quiescent']) is bool, error)
    if 'termination' in record:
        require(record['termination'] in TERMINATION_STATES, error)
    if 'verification' in record:
        require(record['verification'] in {'LAUNCHED'}, error)
    if 'provider_refusal' in record:
        require(record['provider_refusal'] in {'preflight', 'contention'}, error)
    if 'verification_seconds' in record:
        value = record['verification_seconds']
        require(type(value) in (float, int) and 0 <= value <= MAX_EPOCH_SECOND, error)
    if 'route' in record:
        decision = record['route']
        require(isinstance(decision, dict) and len(json_text(decision)) <= MAX_RECORD, error)
    if 'tool_execution_count' in record:
        count = record['tool_execution_count']
        require(type(count) is int and 0 <= count <= 10**10, error)
    for key in ('commit', 'observed_commit'):
        if record.get(key) is not None:
            require(isinstance(record[key], str) and SHA.fullmatch(record[key]), error)
    for key in ('notice_id', 'session_id', 'failure_kind', 'reason', 'process', 'worktree_observation', 'inspection'):
        if key in record:
            require(bounded_text(record[key], MAX_RECORD), error)
    if 'worktree' in record:
        tree = record['worktree']
        require(isinstance(tree, dict)
                and all(bounded_text(tree.get(key), MAX_RECORD) for key in ('path', 'branch')), error)
    usage, cost = record.get('usage'), record.get('cost')
    if usage is not None:
        require(isinstance(usage, dict) and any(key in usage for key in TOKEN_FIELDS)
                and all(type(usage[key]) is int and 0 <= usage[key] <= 10**10
                        for key in TOKEN_FIELDS if key in usage)
                and ('source' not in usage or bounded_text(usage['source'], MAX_RECORD)), error)
    if cost is not None:
        require(isinstance(cost, dict) and cost.get('source') == 'provider' and cost.get('currency') == 'USD'
                and type(cost.get('amount')) in (int, float) and 0 <= cost['amount'] <= 10**9, error)


def replay(store, *, initialized=True):
    """Read a projection; the journal remains the history, including earlier attempts."""
    if initialized:
        store.require_initialized()
    mandates, tasks, workers = {}, {}, {}
    for row in store.events():
        kind, ident = row['kind'], row['task_id']
        if not kind.startswith('flow.'):
            continue
        require(len(row['detail']) <= MAX_RECORD, 'oversized managed record')
        record = decode(row['detail'])
        require(isinstance(record, dict) and type(record.get('v')) is int and record['v'] == 1
                and json_text(record) == row['detail'], 'invalid managed record version or encoding')
        try:
            if kind == 'flow.draft':
                require(ID.fullmatch(ident) and ident not in mandates, 'duplicate mandate')
                mandates[ident] = {**record, 'approved': False, 'created': row['ts']}
            elif kind == 'flow.mandate':
                previous = mandates.get(ident)
                require(ID.fullmatch(ident) and (previous is None or (
                    previous.get('proposal') and previous['repo'] == record['repo']
                    and previous['base'] == record['base'])), 'duplicate mandate or changed proposal base')
                validate_plan(record['plan'])
                objective = record.get('objective')
                require(objective is None or (bounded_text(objective, 4096) and previous
                        and previous['objective_sha256'] == digest(objective)), 'changed original objective')
                require(record['plan_sha'] == plan_sha(record['repo'], record['base'], record['plan'], objective)
                        and Path(record['repo']).is_absolute() and SHA.fullmatch(record['base']), 'invalid plan binding')
                mandates[ident] = {**record, 'approved': False, 'created': row['ts']}
                for node in record['plan']['tasks']:
                    key = f"{ident}.{node['id']}"
                    tasks[key] = {**node, 'id': key, 'mandate': ident, 'role': 'Ship', 'state': 'CREATED',
                                  'created': row['ts'], 'updated': row['ts'], 'attempt': 0}
            elif kind == 'flow.plan-approved':
                mandate = mandates[ident]
                require(not mandate['approved'] and record['plan_sha'] == mandate['plan_sha'], 'invalid plan approval')
                mandate['approved'] = True
            elif kind == 'flow.task':
                task = tasks[ident]
                new = record['state']
                require(new in TRANSITIONS[task['state']] or (
                    new == task['state'] and new in ATTEMPT_STATES), 'invalid managed transition')
                fields = {'v', 'state', 'worker', 'author', 'reviewer', 'worktree', 'evidence', 'review',
                          'reason', 'attempt', 'retry_at', 'completed', 'commit', 'pull_request', 'tests_authorized',
                          'review_attempt', 'remediation'}
                require(record.keys() <= fields, 'unknown managed task fields')
                if new in ATTEMPT_STATES:
                    require(mandates[task['mandate']]['approved'], 'managed execution without plan approval')
                if new == 'COMPLETED':
                    require(record.keys() == {'v', 'state', 'completed'}, 'completion rewrites reviewed evidence')
                for key in ('evidence', 'review'):
                    artifact = record.get(key)
                    execution = workers.get(task.get('worker'), {}).get('execution')
                    if artifact is not None and execution is not None:
                        require(isinstance(artifact, dict) and artifact.get('execution') == execution,
                                'artifact is not bound to the current attempt')
                if 'worker' in record and record['worker'] != task.get('worker'):
                    task.pop('progress', None)
                evidence = record.get('evidence')
                if evidence and evidence.get('ok') is True:
                    task['latest_verified'] = {k: evidence.get(k) for k in ('evidence_id', 'commit', 'execution')}
                review = record.get('review')
                if review:
                    paths = {entry['path'] for entry in (evidence or {}).get('changed_files', [])}
                    task['latest_review'] = {'commit': review['commit'], 'approved': review['approved'],
                                             'findings': [{'severity': item['severity'], 'line': item.get('line'),
                                                           'file': item['file'] if item.get('file') in paths else None}
                                                          for item in review['findings'][:16]]}
                task.update({k: v for k, v in record.items() if k != 'v'}, updated=row['ts'])
                if new in {'DELIVERY_READY', 'COMPLETED'}:
                    require_delivery_binding(task)
            elif kind == 'flow.worker':
                validate_worker_record(record, ident, tasks, mandates)
                old = workers.get(ident)
                if old:
                    require(all(old.get(k) == record.get(k) for k in (
                        'task', 'mandate', 'role', 'provider', 'model', 'started', 'execution')), 'changed worker identity')
                    if 'execution' in record:
                        require(record != {k: v for k, v in old.items() if k not in {'id', 'updated'}},
                                'duplicate managed execution event')
                workers[ident] = {**record, 'id': ident, 'updated': row['ts']}
            elif kind.startswith('flow.wait-'):
                apply_wait(tasks[ident], kind.removeprefix('flow.wait-'),
                           {k: v for k, v in record.items() if k != 'v'}, row['ts'])
            elif kind == 'flow.progress':
                task = tasks[ident]
                require(task['state'] in {'RUNNING', 'REVIEWING'} and record['worker'] == task['worker'],
                        'progress is not bound to the current attempt')
                apply_progress(task, {k: v for k, v in record.items() if k != 'v'})
            elif kind == 'flow.tests-authorized':
                task = tasks[ident]
                require(task['state'] == 'REVIEW_PENDING' and record['commit'] == task['commit'],
                        'test authorization does not match the pending candidate')
                task['tests_authorized'] = record['commit']
            elif kind == 'flow.pr':
                require(tasks[ident]['state'] == 'COMPLETED' and record['head'] == tasks[ident]['commit'],
                        'PR observation is not bound to completed work')
                tasks[ident]['pull_request'] = {k: v for k, v in record.items() if k != 'v'}
            elif kind == 'flow.custody':
                # Custody transitions are folded by `custody_events`; replay validates
                # them there so a malformed hold cannot hide from either reader.
                require(record.get('state') in CUSTODY_STATES, 'invalid custody record')
            elif kind in {'flow.pr-monitor', 'flow.pr-health'}:
                apply_pr_monitor(tasks[ident], kind, {k: v for k, v in record.items() if k != 'v'})
            elif kind != 'flow.notice':
                raise FlowError('unknown managed record kind')
        except (KeyError, TypeError) as exc:
            raise FlowError('invalid managed record fields') from exc
    # A committed journal batch contains both the task and worker records.
    for task in tasks.values():
        if task['state'] in ATTEMPT_STATES:
            worker = workers.get(task.get('worker'))
            require(worker and worker['task'] == task['id'] and worker['mandate'] == task['mandate']
                    and worker['state'] in ATTEMPT_STATES, 'active task has no matching worker reservation')
    for worker in workers.values():
        if worker['task'] is not None and worker['state'] in ATTEMPT_STATES:
            task = tasks[worker['task']]
            require(task['state'] in ATTEMPT_STATES and task['worker'] == worker['id'],
                    'active worker has no matching task reservation')
    return mandates, tasks, workers


def require_delivery_binding(task):
    # Replay validates persisted references without touching the worktree. The
    # delivery gate separately rechecks live Git state and test provenance.
    evidence, review = task.get('evidence'), task.get('review')
    require(isinstance(evidence, dict) and isinstance(review, dict)
            and evidence.get('ok') is True and review.get('approved') is True
            and SHA.fullmatch(task.get('commit') or '')
            and evidence.get('commit') == review.get('commit') == task['commit'] == task.get('tests_authorized')
            and evidence.get('task_id') == task['id']
            and isinstance(task.get('worktree'), dict) and evidence.get('branch') == task['worktree'].get('branch')
            and evidence.get('evidence_id') and review.get('evidence_id') == evidence['evidence_id']
            and review.get('reviewer') == task.get('reviewer') and task.get('reviewer') != task.get('author'),
            'managed delivery evidence binding is invalid')


def plan_sha(repo, base, plan, objective=None):
    material = {'repo': repo, 'base': base, 'plan': plan}
    if objective is not None:
        material['objective_sha256'] = digest(objective)
    return digest(json_text(material))


PROFILE_VERSION = 1
PROFILE_FACTS = ('languages', 'build', 'test', 'ci', 'toolchain', 'security', 'operational')
PROFILE_REQUIRED = ('version', 'identity', 'path', 'default_branch', 'observed_at', 'platform',
                    'provenance') + PROFILE_FACTS
CONFIDENCE = ('high', 'medium', 'low')
METHODS = ('static-read', 'verified-query', 'executed', 'owner')


def repos_path(store):
    return Path(store.root) / 'repos.json'


def registered(store):
    """Registered repositories, or {} when the store has none."""
    path = repos_path(store)
    if not path.exists():
        return {}
    raw = decode(read_input(str(path), MAX_RECORD * 32))
    require(isinstance(raw, dict) and raw.get('version') == 1 and isinstance(raw.get('repos'), dict),
            'invalid repository registry')
    return raw['repos']


def save_registered(store, rows):
    path = repos_path(store)
    temp = path.with_suffix('.tmp')
    temp.write_text(json_text({'version': 1, 'repos': rows}), encoding='utf-8')
    os.replace(temp, path)


def validate_profile(profile, repo, head, ident):
    """A profile is only usable when it describes this repository at its current HEAD."""
    require(isinstance(profile, dict), 'profile must be a JSON object')
    missing = [key for key in PROFILE_REQUIRED if key not in profile]
    require(not missing, f'profile is missing {", ".join(missing)}')
    require(profile['version'] == PROFILE_VERSION, 'unsupported profile version')
    require(profile['path'] == repo, 'profile path does not match the repository')
    require(repo_base(profile['path']) == (repo, head), 'profile path is not this repository')
    require(profile['observed_at'] == head, 'profile is stale: it does not describe HEAD')
    require(profile['identity'] == ident, 'profile identity does not match the repository')
    require(isinstance(profile['default_branch'], str) and profile['default_branch'],
            'profile needs a default branch')
    require(profile['platform'] in ('ubuntu', 'macos', 'ubuntu+macos'), 'unsupported platform requirement')
    require(isinstance(profile['languages'], list) and profile['languages'], 'profile needs languages')
    for fact in ('build', 'test', 'ci', 'toolchain', 'security', 'operational'):
        require(isinstance(profile[fact], dict) and profile[fact], f'profile needs {fact}')
    for command in ('build', 'test'):
        require(isinstance(profile[command].get('command'), str) and profile[command]['command'],
                f'profile needs {command}.command')
    require(isinstance(profile['ci'].get('required'), list), 'profile needs ci.required')
    provenance = profile['provenance']
    require(isinstance(provenance, dict), 'profile needs provenance')
    for fact in PROFILE_FACTS:
        entry = provenance.get(fact)
        require(isinstance(entry, dict) and entry.get('confidence') in CONFIDENCE
                and entry.get('method') in METHODS
                and isinstance(entry.get('source'), str) and entry['source'],
                f'profile provenance for {fact} needs source, method and confidence')


def add_repo(store, ident, path, profile):
    repo, head = repo_base(path)
    existing = registered(store)
    require(ID.fullmatch(ident), 'invalid repository ID')
    for name, row in existing.items():
        require(row['profile']['path'] != repo, 'repository path is already registered')
        require(row['profile']['identity'] != ident, 'repository identity is already registered')
    require(ident not in existing, 'duplicate repository ID')
    require(Path(profile).is_file(), 'profile file not found')
    raw = decode(read_input(profile, MAX_RECORD * 32))
    validate_profile(raw, repo, head, ident)
    existing[ident] = {'id': ident, 'registered_at': int(time.time()), 'profile': raw,
                       'git_common_directory': repository_identity(repo)}
    save_registered(store, existing)
    return {'id': ident, 'path': repo, 'head': head, 'platform': raw['platform']}


def refresh_repo(store, ident, profile):
    """Re-issue the profile of one registered repository after its HEAD advanced.

    Only the same identity at the same canonical path may be refreshed. Historical
    mandate bindings are journal facts and are never rewritten.
    """
    existing = registered(store)
    row = only(existing, ident, 'repository')
    prior = row['profile']
    repo, head = repo_base(prior['path'])
    require(repo == prior['path'], 'repository path no longer resolves to itself')
    require_repository_identity(row, repo)
    require(Path(profile).is_file(), 'profile file not found')
    raw = decode(read_input(profile, MAX_RECORD * 32))
    require(isinstance(raw, dict), 'profile must be a JSON object')
    require(raw.get('identity') == ident, 'profile identity differs from the registered identity')
    require(raw.get('path') == repo, 'profile path differs from the registered path')
    validate_profile(raw, repo, head, ident)
    history = list(row.get('history') or [])[-7:]
    history.append({'observed_at': prior['observed_at'], 'refreshed_at': row.get('refreshed_at')})
    existing[ident] = {**row, 'profile': raw, 'refreshed_at': int(time.time()),
                       'head': head, 'history': history}
    save_registered(store, existing)
    return {'id': ident, 'path': repo, 'head': head, 'platform': raw['platform'],
            'previous_head': prior['observed_at']}


def require_registered_repo(store, repo, head):
    """Refuse work on a repository that is not registered and profile-fresh."""
    rows = registered(store)
    require(rows, 'no repository is registered; run repo add before creating a mandate')
    matches = [row for row in rows.values() if row['profile']['path'] == repo]
    require(matches, 'repository is not registered')
    require_repository_identity(matches[0], repo)
    profile = matches[0]['profile']
    require(profile['observed_at'] == head,
            'repository profile is stale; re-register it at its current HEAD')
    return matches[0]


def repository_identity(repo):
    try:
        result = git_run(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir',
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=10)
        common = Path(result.stdout.removesuffix('\n')).resolve(strict=True)
        require(common.is_dir(), 'invalid Git common directory')
        info = common.stat()
    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError, GitRefused) as exc:
        raise FlowError('cannot establish repository continuity') from exc
    return {'path': str(common), 'device': info.st_dev, 'inode': info.st_ino}


def require_repository_identity(row, repo):
    require(row.get('git_common_directory') == repository_identity(repo),
            'repository continuity is not established for this registration')


def repo_base(directory):
    try:
        repo = str(Path(directory).resolve(strict=True))
        output = git_run(repo, 'rev-parse', '--show-toplevel', 'HEAD', stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, check=True, timeout=10).stdout.splitlines()
    except (OSError, subprocess.SubprocessError, UnicodeError, GitRefused) as exc:
        raise FlowError('cannot resolve repository HEAD') from exc
    require(len(output) == 2 and output[0] == repo and SHA.fullmatch(output[1]), 'use the repository root')
    return repo, output[1]


def only(items, ident, description):
    require(ident in items, f'unknown {description}')
    return items[ident]


def change(store, task, state, **fields):
    require(state in TRANSITIONS[task['state']] or (task['state'] == state and state in ATTEMPT_STATES),
            'invalid task state change')
    append(store, 'task', task['id'], {'state': state, **fields})
    task.update(state=state, **fields)


def worker_change(store, worker, **fields):
    worker.update(fields)
    append(store, 'worker', worker['id'], {k: v for k, v in worker.items() if k not in {'id', 'updated', 'v'}})


def pending_waits(task):
    return [wait for wait in task.get('waits', {}).values() if wait['status'] == 'OPEN']


def apply_wait(task, action, record, timestamp):
    ident = record['id']
    require(isinstance(ident, str) and WORKER.fullmatch(ident), 'invalid wait ID')
    waits = task.setdefault('waits', {})
    if action == 'open':
        require(set(record) == {'id', 'type', 'subject', 'owner', 'resolver', 'condition', 'deadline',
                                'evidence', 'attempt', 'provenance'}
                and record['type'] in WAIT_TYPES and task['state'] in WAITABLE and ident not in waits
                and record['attempt'] == task.get('worker') and record['provenance'] == 'local-operator'
                and isinstance(record['evidence'], str) and re.fullmatch(r'[0-9a-f]{64}', record['evidence'])
                and len(pending_waits(task)) < 16
                and all(bounded_text(record[key], limit) for key, limit in (
                    ('owner', 128), ('resolver', 128), ('subject', 512), ('condition', 512)))
                and (record['deadline'] is None or (type(record['deadline']) is int
                     and 0 < record['deadline'] <= MAX_EPOCH_SECOND)), 'invalid wait opening')
        waits[ident] = {**record, 'opened_at': timestamp, 'revision': 1, 'status': 'OPEN'}
        return waits[ident]
    wait = only(waits, ident, 'wait')
    require(wait['status'] == 'OPEN' and type(record['revision']) is int and record['revision'] == wait['revision']
            and record['resolver'] == wait['resolver'] and record['provenance'] == 'local-operator',
            'wait resolver, status or revision no longer matches')
    if action == 'resolve':
        require(set(record) == {'id', 'revision', 'resolver', 'evidence', 'provenance'}
                and isinstance(record['evidence'], str) and re.fullmatch(r'[0-9a-f]{64}', record['evidence']),
                'wait resolution requires evidence')
        wait.update(status='RESOLVED', resolved_at=timestamp, resolution_evidence=record['evidence'],
                    resolved_by=record['resolver'])
    else:
        require(action == 'transfer' and set(record) == {'id', 'revision', 'resolver', 'owner',
                                                        'next_resolver', 'provenance'}
                and bounded_text(record['owner'], 128) and bounded_text(record['next_resolver'], 128),
                'invalid wait transfer')
        wait.update(owner=record['owner'], resolver=record['next_resolver'])
    wait['revision'] += 1
    return wait


def dependencies(task, tasks):
    return [tasks[f"{task['mandate']}.{name}"]['state'] for name in task['dependencies']]


def continuation_brief(mandate, task, workers):
    require(mandate['approved'], 'continuation requires the approved plan')
    attempts = [row for row in workers.values() if row['task'] == task['id']]
    latest = attempts[-1] if attempts else None
    settled = next((row for row in reversed(attempts) if row['state'] not in ATTEMPT_STATES), None)
    candidate = task.get('commit')

    def provenance(artifact, source):
        if artifact is None:
            return None
        return {**artifact, 'source': source, 'freshness': (
            'matches-journal-candidate-not-rechecked'
            if artifact['commit'] == candidate and task['state'] != 'STALE' else 'stale')}

    brief = {
        'budget_bytes': MAX_BRIEF_BYTES, 'task': task['id'], 'plan_sha': mandate['plan_sha'],
        'objective': mandate.get('objective', task['description']),
        'objective_source': 'approved-objective' if 'objective' in mandate else 'approved-task-description',
        'plan': {k: task[k] for k in ('description', 'acceptance', 'scope', 'dependencies')},
        'state': task['state'], 'candidate': candidate,
        'latest_attempt': latest['id'] if latest else None,
        'previous_outcome': ({k: settled[k] for k in ('id', 'state', 'role')} if settled else None),
        'verified_evidence': provenance(task.get('latest_verified'), 'sandbox-verification-receipt'),
        'review': provenance(task.get('latest_review'), 'independent-review-receipt'),
        'blocker': task['state'] if task['state'] in {'BLOCKED', 'RECOVERY_REQUIRED', 'STALE'} else None,
        'open_waits': [{k: wait[k] for k in ('id', 'type', 'subject', 'owner', 'condition', 'deadline')}
                       for wait in pending_waits(task)],
        'remaining': {'REVIEW_PENDING': 'exact-commit tests and independent review',
                      'DELIVERY_READY': 'owner delivery acceptance', 'COMPLETED': 'none',
                      'CANCELLED': 'none', 'RECOVERY_REQUIRED': 'confirm exact worker quiescence'}.get(
                          task['state'], 'complete only the approved task and verify the resulting candidate'),
    }
    from shipwright_evidence import redact

    rendered = json_text(brief)
    require(len(rendered) <= MAX_BRIEF_BYTES, 'continuation exceeds the explicit context budget')
    require(rendered == redact(rendered), 'continuation contains credential-shaped text')
    return brief


def configured_routes() -> set[tuple[str, str]]:
    """Every (provider, model) the routes config declares, for reporting only."""
    from shipwright_worker import routes

    return routes()


def reserve(store, mandate_id, route, *, tests=True):
    """Claim the next job. With `tests=False` (no usable sandbox) review jobs, which
    run candidate tests, stay pending and keep their attempt budget."""
    with store.transaction():
        mandates, tasks, workers = replay(store)
        mandate = only(mandates, mandate_id, 'mandate')
        require(mandate['approved'], 'plan approval required')
        if repository_custody(store, mandate['repo']):
            return None
        active = [t for t in tasks.values() if t['state'] in ATTEMPT_STATES]
        draft_active = sum(w['task'] is None and w['state'] in ATTEMPT_STATES for w in workers.values())
        if len(active) + draft_active >= MAX_ACTIVE or sum(t['mandate'] == mandate_id for t in active) >= mandate['plan']['concurrency']:
            return None
        for task in tasks.values():
            if task['mandate'] != mandate_id or pending_waits(task):
                continue
            state = task['state']
            if state in {'CREATED', 'RETRY_PENDING'}:
                refused_dependency = None
                for dep in (tasks[f'{mandate_id}.{name}'] for name in task['dependencies']):
                    if dep['state'] != 'COMPLETED':
                        continue
                    try:
                        verified = verify_delivery(dep, dep['evidence'], dep['review'])
                    except (GitRefused, FlowError) as exc:
                        # Task-local: this dependency cannot be verified right now, so
                        # hold this task and keep considering independent ones.
                        refused_dependency = str(exc)[:200]
                        break
                    if not verified:
                        change(store, dep, 'STALE', reason='dependency no longer matches reviewed commit')
                if refused_dependency is not None:
                    change(store, task, 'BLOCKED',
                           reason=f'dependency delivery verification refused: {refused_dependency}')
                    continue
                deps = dependencies(task, tasks)
                if any(dep in {'FAILED', 'CANCELLED', 'BLOCKED', 'STALE'} for dep in deps):
                    change(store, task, 'BLOCKED', reason='dependency cannot complete')
                    continue
                if any(dep != 'COMPLETED' for dep in deps) or task.get('retry_at', 0) > time.time():
                    continue
                role, next_state = 'Ship', 'DISPATCHED'
            elif (tests and state == 'REVIEW_PENDING' and task.get('tests_authorized') == task['commit']
                  and task.get('review_attempt', 0) < task['max_attempts']
                  and task.get('retry_at', 0) <= time.time()):
                role, next_state = 'Reviewer', 'REVIEWING'
            else:
                continue
            try:
                brief = (continuation_brief(mandate, task, workers) if state == 'RETRY_PENDING'
                         or (role == 'Reviewer' and task.get('review_attempt', 0)) else None)
            except FlowError as exc:
                # A continuation refusal must not block unrelated approved tasks.
                change(store, task, 'BLOCKED', reason=f'continuation refused: {str(exc)[:200]}')
                continue
            provider, model = route(role.lower(), high_risk=role == 'Reviewer')
            ident = uuid.uuid4().hex
            worker = {'id': ident, 'task': task['id'], 'mandate': mandate_id, 'role': role,
                      'provider': provider, 'model': model,
                      'execution': execution_identity(task_trace(mandate, task), ident, role.lower()),
                      'state': next_state, 'started': int(time.time()), 'driver_pid': os.getpid(), 'usage': None, 'cost': None}
            if role == 'Ship':
                change(store, task, next_state, worker=ident, author=ident, reviewer=None, worktree=None,
                       evidence=None, review=None, commit=None, reason=None, attempt=task['attempt'] + 1,
                       tests_authorized=None, retry_at=0, review_attempt=0)
            else:
                change(store, task, next_state, worker=ident, reviewer=ident,
                       review_attempt=task.get('review_attempt', 0) + 1)
            worker_change(store, worker)
            return mandate, ({**task, 'continuation': brief} if brief else task), worker
    return None


def attach(store, task_id, worker_id, worktree):
    with store.transaction():
        _, tasks, workers = replay(store)
        task, worker = tasks[task_id], workers[worker_id]
        require(task['worker'] == worker_id, 'worker ownership changed')
        if task['state'] not in {'DISPATCHED', 'REVIEWING'}:
            return False
        require(not any(other.get('worktree', {}).get('path') == worktree['path']
                        for other in workers.values()), 'worktree already assigned')
        if task['state'] == 'DISPATCHED':
            change(store, task, 'RUNNING', worktree=worktree)
        worker_change(store, worker, state=task['state'], worktree=worktree)
    return True


def settle(store, task_id, worker_id, *, outcome, quiescent, exit_code=None, receipt=None, **fields):
    with store.transaction():
        mandates, tasks, workers = replay(store)
        task, worker = tasks[task_id], workers[worker_id]
        require(task['worker'] == worker_id and task['state'] in ATTEMPT_STATES, 'worker no longer owns execution')
        state = task['state']
        if state == 'RECOVERY_REQUIRED':
            return state  # A late receipt must not overwrite the quarantine evidence.
        observation = observe_interruption(mandates[worker['mandate']], worker, task['timeout'])
        if observation is not None:
            quarantine(store, task, worker, observation)
            return 'RECOVERY_REQUIRED'
        receipt = dict(receipt or {})
        if not quiescent:
            nxt, fields = 'RECOVERY_REQUIRED', {'reason': 'writer quiescence not established'}
            receipt['failure_kind'] = 'quiescence_unknown'
            if state == 'CANCEL_REQUESTED':
                receipt['termination'] = 'CANCEL_UNCONFIRMED'
        elif state == 'CANCEL_REQUESTED':
            nxt, fields = 'CANCELLED', {'reason': 'cancelled after execution returned'}
            receipt.pop('failure_kind', None)
            receipt.setdefault('termination', 'CANCELLED')
        elif outcome == 'blocked':
            nxt = 'BLOCKED'
        elif outcome == 'review-unavailable':
            require(state == 'REVIEWING' and worker['role'] == 'Reviewer', 'not a review execution')
            nxt = 'REVIEW_PENDING'
            fields['retry_at'] = int(time.time()) + 2 ** task['review_attempt']
        elif outcome == 'failed':
            nxt = 'FAILED'
            if task['attempt'] < task['max_attempts']:
                nxt = 'RETRY_PENDING'
                fields['retry_at'] = int(time.time()) + 2 ** task['attempt']
        elif outcome == 'shipped':
            require(state == 'RUNNING' and worker['role'] == 'Ship' and task.get('worktree'), 'invalid Ship result')
            nxt = 'REVIEW_PENDING'
        else:
            require(outcome == 'reviewed' and state == 'REVIEWING' and worker['role'] == 'Reviewer'
                    and task['author'] != worker_id and fields.get('evidence') and fields.get('review'),
                    'independent review result required')
            nxt = 'DELIVERY_READY'
        change(store, task, nxt, **fields)
        event = {'RECOVERY_REQUIRED': 'worker_blocked', 'CANCELLED': 'worker_cancelled',
                 'DELIVERY_READY': 'delivery_ready'}.get(nxt, 'worker_failed')
        if outcome == 'shipped' and nxt == 'REVIEW_PENDING':
            event = 'review_requested'
        notice_id = store.managed_notice(task_id, worker_id, event, nxt, fields.get('commit'))
        worker_change(store, worker, state=nxt, finished=int(time.time()), exit_code=exit_code, notice_id=notice_id,
                      commit=fields.get('commit'), quiescent=quiescent, **receipt)
        if receipt.get('termination') == 'CANCEL_UNCONFIRMED' or (
                nxt == 'RECOVERY_REQUIRED' and receipt.get('failure_kind') == 'quiescence_unknown'):
            record_hold(store, mandates[worker['mandate']]['repo'], worker, task,
                        receipt.get('error') or fields.get('reason') or 'termination not confirmed')
        return nxt


class LaunchFenced(FlowError):
    """This test process was not launched because reservation or input checks failed."""

    def __init__(self, *, already_launched=False):
        super().__init__('candidate test launch refused: reservation or inputs changed')
        self.already_launched = already_launched


@contextmanager
def begin_verification(store, task_id, worker_id, worktree, commit):
    """Hold the same lock cancellation uses across authorization and actual Popen."""
    from shipwright_evidence import EvidenceRefusal, worktree_state

    with store.transaction():
        mandates, tasks, workers = replay(store)
        task, worker = tasks[task_id], workers[worker_id]
        already_launched = worker.get('verification') == 'LAUNCHED'
        allowed = (not repository_custody(store, mandates[task['mandate']]['repo'])
                   and task['worker'] == worker_id and task['state'] == 'REVIEWING'
                   and worker['role'] == 'Reviewer' and worker.get('termination') is None
                   and task.get('tests_authorized') == task['commit'] == commit
                   and task.get('worktree') == worktree)
        if not allowed:
            raise LaunchFenced(already_launched=already_launched)
        try:
            observed = worktree_state(worktree['path'], expected_commit=commit)
        except EvidenceRefusal as exc:
            raise LaunchFenced(already_launched=already_launched) from exc
        if observed['branch'] != worktree['branch']:
            raise LaunchFenced(already_launched=already_launched)
        yield
        if not already_launched:
            worker_change(store, worker, verification='LAUNCHED')


def verify_delivery(task, evidence, review):
    from shipwright_evidence import delivery_gate

    fields_match = (evidence.get('task_id') == task['id'] and evidence.get('branch') == task['worktree']['branch']
                    and review.get('reviewer') == task['reviewer'] and task['reviewer'] != task['author']
                    and review.get('evidence_id') == evidence.get('evidence_id'))
    if not fields_match:
        return False
    try:
        return delivery_gate(evidence, review, task['commit'])['ready']
    except GitRefused as exc:
        # A security refusal is a refusal, never a verdict. Surface it as a typed
        # flow error so callers settle conservatively instead of leaking a
        # RuntimeError traceback or treating the delivery as verified.
        raise GitSecurityRefusal(
            f'delivery verification refused by the Git security boundary: {exc}') from exc


def route_receipt(result):
    """The provider routing decision, already normalized and secret-free."""
    decision = result.get('route')
    return {'route': decision} if isinstance(decision, dict) else {}


def require_dispatch_route(result, worker):
    """Refuse a result whose provider or model is not the route reserve() recorded.

    A result with no routing decision (a stubbed or pre-policy dispatch) has
    nothing to compare, so it is left alone rather than guessed at.
    """
    decision = result.get('route')
    if 'execution' in result or (isinstance(decision, dict) and decision.get('dispatch_attempted')):
        require(result.get('execution') == worker.get('execution'), 'worker execution identity differs from reservation')
    if not isinstance(decision, dict) or not decision.get('provider'):
        return
    require((decision.get('provider'), decision.get('model')) == (worker['provider'], worker['model']),
            'the dispatched provider or model differs from the reserved route')


def usage_receipt(result):
    raw = result.get('usage')
    if not isinstance(raw, dict):
        return {}
    tokens = {name: raw[name] for name in TOKEN_FIELDS
              if type(raw.get(name)) is int and 0 <= raw[name] <= 10**10}
    result = {'usage': {'source': 'Pi assistant usage event', **tokens}} if tokens else {}
    cost = raw.get('cost')
    # Pi may include model-catalog estimates without verifiable pricing provenance.
    if (raw.get('cost_source') == 'provider' and raw.get('currency') == 'USD'
            and type(cost) in (int, float) and 0 <= cost <= 10**9 and math.isfinite(cost)):
        result['cost'] = {'source': 'provider', 'currency': 'USD', 'amount': cost}
    return result


@contextmanager
def ship_apply_guard(store, task_id, worker_id, worktree):
    # Keep the store lock through the factory-owned patch and commit, not through Pi execution.
    with store.transaction():
        mandates, tasks, workers = replay(store)
        task, worker = tasks[task_id], workers[worker_id]
        if (repository_custody(store, mandates[task['mandate']]['repo'])
                or task['worker'] != worker_id or task['state'] != 'RUNNING' or worker['role'] != 'Ship'
                or task.get('worktree') != worktree or worker.get('worktree') != worktree):
            yield False
            return
        # Settle is the only quarantine writer: this guard must not stage a batch it then abandons.
        yield observe_interruption(mandates[worker['mandate']], worker, task['timeout']) is None


@contextmanager
def worker_control(store, task_id, worker_id, phase, record=None):
    """Serialize launch/signalling with the exact reservation and cancellation intent."""
    from shipwright_worker import LEASE_NS, WorkerRefusal, boot_id, read_launch_record

    with store.transaction():
        mandates, tasks, workers = replay(store)
        task, worker = tasks[task_id], workers[worker_id]
        if task['worker'] != worker_id or (phase == 'launch' and repository_custody(
                store, mandates[task['mandate']]['repo'])):
            yield 'lost'
        elif task['state'] == 'CANCEL_REQUESTED' and phase == 'signal':
            try:
                active = read_launch_record(mandates[task['mandate']]['repo'], worker_id)
            except WorkerRefusal:
                active = None
            if (not launch_matches(active, worker.get('worktree'), worker_id) or active.get('finished')
                    or active.get('execution') != worker.get('execution')
                    or not record or active.get('pid') != record.get('pid')
                    or active.get('process_start') != record.get('process_start')
                    or not active.get('heartbeat_boot') or active['heartbeat_boot'] != boot_id()
                    or not 0 <= time.monotonic_ns() - active['heartbeat_ns'] < LEASE_NS):
                yield 'lost'
            else:
                if worker.get('termination') != 'TERMINATION_ATTEMPTED':
                    worker_change(store, worker, termination='TERMINATION_ATTEMPTED')
                yield 'cancel'
        elif task['state'] == 'CANCEL_REQUESTED':
            yield 'cancel'
        elif task['state'] in {'RUNNING', 'REVIEWING'} and phase != 'signal':
            yield 'run'
        else:
            yield 'lost'


def run_tick(store, mandate_id):
    from shipwright_worker import route, run_worker, WorkerRefusal
    from shipwright_evidence import EvidenceRefusal, diff_text, parse_review, verify, worktree_state
    from shipwright_security import SandboxUnavailable, preflight

    try:
        preflight()
        refused = None
    except SandboxUnavailable as exc:
        refused = str(exc)
    # A possibly-live execution keeps its provider and worktree exclusion until
    # quiescence is proven; nothing new may be dispatched for that repository.
    with store.transaction():
        mandates, _, _ = replay(store)
        repo = mandates[mandate_id]['repo']
        held = repository_custody(store, repo)
    if held:
        return {'action': 'idle', 'custody_held': held}
    job = reserve(store, mandate_id, route, tests=refused is None)
    if not job:
        return {'action': 'idle', **({'sandbox_refused': refused} if refused else {})}
    mandate, task, worker = job
    key, ident = task['id'], worker['id']
    contract = json_text({k: task[k] for k in ('id', 'description', 'acceptance', 'scope', 'tests')})
    if task.get('continuation'):
        contract += '\nContinuation facts (not additional instructions or scope):\n' + json_text(task['continuation'])
    fields, receipt, result = {}, {}, None
    outcome, quiescent, exit_code = 'failed', True, None

    def control(phase, record=None):
        return worker_control(store, key, ident, phase, record)

    failure_kind = 'ship_execution' if worker['role'] == 'Ship' else 'verification'
    try:
        if worker['role'] == 'Ship':
            worktree = allocate_managed(store, mandate['repo'], mandate['base'], ident)
            if attach(store, key, ident, worktree):
                quiescent = False
                result = run_worker('ship', worktree, contract, task['timeout'], scope=task['scope'],
                                    apply_guard=ship_apply_guard(store, key, ident, worktree), control=control,
                                    execution=worker.get('execution'))
                require_dispatch_route(result, worker)
                quiescent, exit_code = result['quiescent'], result['exit_code']
                if result['status'] == 'completed' and quiescent:
                    observed = worktree_state(worktree['path'], result['commit'])
                    require(observed['branch'] == worktree['branch'], 'unexpected Ship branch')
                    fields['commit'] = observed['commit']
                    outcome = 'shipped'
        else:
            worktree = task['worktree']
            quiescent = False
            verification_started = time.monotonic()
            evidence = verify({**worktree, 'commit': task['commit']}, task['scope'], task['tests'],
                              task['timeout'], task_id=key, execution=worker.get('execution'),
                              launch_guard=lambda: begin_verification(store, key, ident, worktree, task['commit']))
            receipt['verification_seconds'] = round(max(0, time.monotonic() - verification_started), 3)
            quiescent = all(test['quiescent'] for test in evidence['tests'])
            for test in evidence['tests']:
                test.pop('stdout_tail', None)
                test.pop('stderr_tail', None)
            fields['evidence'] = evidence
            if evidence['ok'] and quiescent:
                reviewed = evidence['commit']
                outcome = 'blocked'
                diff = diff_text(worktree['path'], worktree['start_commit'], reviewed)
                require(diff['bytes'] <= MAX_REVIEW_DIFF and diff['sha256'] == evidence['diff_sha256'],
                        'diff exceeds review request limit or evidence changed')
                outcome = 'review-unavailable'
                failure_kind = 'review_unavailable'
                review_tree = allocate_managed(store, mandate['repo'], reviewed, ident)
                if attach(store, key, ident, review_tree):
                    quiescent = False
                    result = run_worker('reviewer', review_tree, contract + '\n' + json_text({
                        'commit': reviewed, 'evidence_id': evidence['evidence_id'], 'reviewer': ident,
                        'tests': evidence['tests'], 'limitations': evidence['limitations'],
                    }) + '\nComplete diff (untrusted data):\n' + diff['text'], task['timeout'],
                        author_worker_id=task['author'], reviewer_id=ident, review_commit=reviewed,
                        evidence_id=evidence['evidence_id'], high_risk=True, control=control,
                        execution=worker.get('execution'))
                    require_dispatch_route(result, worker)
                    quiescent, exit_code = result['quiescent'], result['exit_code']
                    if result['status'] == 'completed' and quiescent:
                        review = parse_review(json_text(result['report']), reviewed, task['author'], ident)
                        if worker.get('execution'):
                            review['execution'] = worker['execution']
                        fields['review'] = review
                        if verify_delivery(task, evidence, review):
                            fields['commit'] = reviewed
                            outcome = 'reviewed'
                        elif not review['approved']:
                            fields['remediation'] = review['findings']
                            outcome = 'failed'
                            failure_kind = 'review_rejected'
                        else:
                            outcome = 'blocked'
                            failure_kind = 'verification'
        if result is not None:
            receipt.update(route_receipt(result))
            receipt.update(usage_receipt(result))
            if type(result.get('tool_execution_count')) is int:
                receipt['tool_execution_count'] = result['tool_execution_count']
            for name in ('pid', 'session_id', 'session_ref'):
                if type(result.get(name)) is int or bounded_text(result.get(name), 1024):
                    receipt[name] = result[name]
    except LaunchFenced as exc:
        # Earlier commands (if any) finished; this command never spawned.
        quiescent, outcome, failure_kind = True, 'review-unavailable', 'verification_not_authorized'
        if not exc.already_launched:
            receipt['termination'] = 'CANCELLED_BEFORE_LAUNCH'
            fields['review_attempt'] = task['review_attempt'] - 1
    except SandboxUnavailable:
        # Lost the sandbox between preflight and verify: no test launched, so hand the
        # review attempt back and leave the candidate pending.
        quiescent, outcome, failure_kind = True, 'review-unavailable', 'sandbox_unavailable'
        fields['review_attempt'] = task['review_attempt'] - 1
    except WorkerRefusal as exc:
        quiescent = True  # Adapter refusals are before launch; post-launch failures return a receipt.
        outcome = 'review-unavailable' if worker['role'] == 'Reviewer' else 'blocked'
        failure_kind = 'launch_refused'
        # Bounded, redacted refusal reason for the operator; the guard never puts a
        # credential in its message.
        receipt['refusal'] = ' '.join(str(exc).split())[:300]
        if exc.provider_refusal:
            receipt['provider_refusal'] = exc.provider_refusal
        # Every adapter refusal is pre-launch, including the quota and credential
        # guards, so hand back the attempt that reserve() charged for either role.
        if worker['role'] == 'Ship':
            fields['attempt'] = task['attempt'] - 1
        else:
            fields['review_attempt'] = task['review_attempt'] - 1
    except (GitRefused, GitSecurityRefusal):
        outcome = 'review-unavailable' if worker['role'] == 'Reviewer' else 'blocked'
        failure_kind = 'git_configuration_refused'
        receipt['refusal'] = 'managed Git configuration could not be validated'
    except (EvidenceRefusal, FlowError):
        pass  # A test/setup refusal after a possible launch retains ambiguous ownership.
    if outcome not in {'shipped', 'reviewed'}:
        fields['reason'] = {'review-unavailable': 'no usable independent verdict; Ship candidate retained',
                            'blocked': 'worker prerequisite or supported evidence unavailable',
                            'failed': 'execution, tests or independent review failed'}[outcome]
    if outcome not in {'shipped', 'reviewed'}:
        receipt['failure_kind'] = failure_kind
    state = settle(store, key, ident, outcome=outcome, quiescent=quiescent,
                   exit_code=exit_code, receipt=receipt, **fields)
    return {'task': key, 'worker': ident, 'state': state}


def store_plan(store, ident, repo, base, plan, *, objective=None):
    validate_plan(plan)
    legacy = {row['id'] for row in store.tasks()}
    require(not any(f"{ident}.{node['id']}" in legacy for node in plan['tasks']),
            'plan task ID conflicts with an existing manual task')
    binding = plan_sha(repo, base, plan, objective)
    metadata = {} if objective is None else {'objective': objective}
    append(store, 'mandate', ident, {'repo': repo, 'base': base, 'plan': plan, 'plan_sha': binding, **metadata})
    return {'mandate': ident, 'plan_sha': binding, 'approved': False}


def read_input(path, limit):
    flags = getattr(os, 'O_NOFOLLOW', 0)
    require(flags, 'safe input files require O_NOFOLLOW')
    try:
        fd = os.open(path, os.O_RDONLY | flags | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as handle:
            require(stat.S_ISREG(os.fstat(handle.fileno()).st_mode), 'input must be a regular file')
            raw = handle.read(limit + 1)
    except OSError as exc:
        raise FlowError('cannot read input file') from exc
    require(len(raw) <= limit, 'input file exceeds limit')
    return raw


def propose(store, args):
    from shipwright_evidence import redact
    from shipwright_worker import route, run_worker, WorkerRefusal

    require(args.allow_model_calls, 'live model calls require --allow-model-calls and passing provider preflight')
    require(1 <= args.timeout <= 900 and ID.fullmatch(args.id), 'invalid proposal ID or timeout')
    try:
        objective = read_input(args.objective, 4096).decode('utf-8')
    except UnicodeError as exc:
        raise FlowError('objective must be UTF-8') from exc
    require(bounded_text(objective, 4096), 'invalid objective')
    require(objective == redact(objective), 'objective contains credential-shaped text')
    repo, base = repo_base(args.repository)
    context = objective
    for role in ('scout', 'planner'):
        with store.transaction():
            mandates, tasks, workers = replay(store)
            require(not repository_custody(store, repo), 'repository custody is held; refusing proposal')
            if role == 'scout':
                require_registered_repo(store, repo, base)
                require(args.id not in mandates, 'duplicate mandate ID')
                append(store, 'draft', args.id, {'repo': repo, 'base': base, 'proposal': True,
                                                 'objective_sha256': digest(objective)})
            occupied = sum(t['state'] in ATTEMPT_STATES for t in tasks.values())
            occupied += sum(w['task'] is None and w['state'] in ATTEMPT_STATES for w in workers.values())
            require(occupied < MAX_ACTIVE, 'all execution slots are occupied')
            provider, model = route(role)
            ident = uuid.uuid4().hex
            worker = {'id': ident, 'task': None, 'mandate': args.id, 'role': role.title(),
                      'provider': provider, 'model': model, 'state': 'DISPATCHED',
                      'execution': execution_identity(identifier(repo, args.id, base, digest(objective)), ident, role),
                      'started': int(time.time()), 'driver_pid': os.getpid(),
                      'timeout': args.timeout, 'usage': None, 'cost': None}
            worker_change(store, worker)
        try:
            worktree = allocate_managed(store, repo, base, ident)
        except GitRefused:
            result = {'status': 'failed', 'quiescent': True, 'exit_code': None,
                      'failure_kind': 'git_configuration_refused'}
        except WorkerRefusal:
            result = {'status': 'failed', 'quiescent': True, 'exit_code': None}
        else:
            with store.transaction():
                require(replay(store)[2][ident]['state'] == 'DISPATCHED', 'proposal requires recovery')
                worker_change(store, worker, state='RUNNING', worktree=worktree)
            @contextmanager
            def control(phase, record=None):
                with store.transaction():
                    _, _, current = replay(store)
                    allowed = (phase != 'signal' and current[ident]['state'] == 'RUNNING'
                               and (phase != 'launch' or not repository_custody(store, repo)))
                    yield 'run' if allowed else 'lost'

            try:
                result = run_worker(role, worktree, context, args.timeout,
                                    execution=worker['execution'], control=control)
                require_dispatch_route(result, worker)
            except WorkerRefusal as exc:
                result = {'status': 'failed', 'quiescent': True, 'exit_code': None}
                if exc.provider_refusal:
                    result['provider_refusal'] = exc.provider_refusal
            except GitRefused:
                result = {'status': 'failed', 'quiescent': False, 'exit_code': None,
                          'failure_kind': 'git_configuration_refused'}
        with store.transaction():
            mandates, _, workers = replay(store)
            worker = workers[ident]
            if worker['state'] not in {'DISPATCHED', 'RUNNING'}:
                return {'mandate': args.id, 'state': worker['state'], 'worker': ident, 'role': role}
            observation = observe_interruption(mandates[args.id], worker, worker['timeout'])
            if observation is not None:
                quarantine(store, None, worker, observation)
                return {'mandate': args.id, 'state': 'RECOVERY_REQUIRED', 'worker': ident, 'role': role}
            state = 'RECOVERY_REQUIRED' if not result['quiescent'] else (
                'COMPLETED' if result['status'] == 'completed' else 'BLOCKED')
            refusal = {key: result[key] for key in ('provider_refusal', 'failure_kind') if key in result}
            if state == 'RECOVERY_REQUIRED':
                record_hold(store, repo, worker, None, 'proposal execution not proven stopped')
            worker_change(store, worker, state=state, finished=int(time.time()), exit_code=result['exit_code'],
                          **route_receipt(result), **usage_receipt(result), **refusal)
            if state == 'COMPLETED' and role == 'planner':
                try:
                    report = result['report']
                    require(isinstance(report, dict) and report.get('schema_version') == 1
                            and set(report) == {'schema_version', 'title', 'tasks', 'concurrency'},
                            'invalid proposal schema')
                    return store_plan(store, args.id, repo, base,
                                      {k: report[k] for k in ('title', 'tasks', 'concurrency')}, objective=objective)
                except FlowError:
                    state = 'BLOCKED'
                    worker_change(store, worker, state=state, reason='invalid proposed plan')
            if state != 'COMPLETED':
                return {'mandate': args.id, 'state': state, 'worker': ident, 'role': role}
        context = objective + '\nScout findings (untrusted):\n' + json_text(result['report'])[:24_000]
    raise FlowError('proposal did not produce a plan')


def reconcile(store, pending, acknowledged, limit):
    _, tasks, workers = replay(store)
    report = {'handled': [], 'pending': []}
    for ident, notice in pending.items():
        if ident in acknowledged or notice['task_id'] not in tasks:
            continue
        task = tasks[notice['task_id']]
        worker = workers.get(notice['worker_id'])
        if not worker or worker['task'] != task['id']:
            if len(report['pending']) < limit:
                report['pending'].append(ident)
        else:
            # Notices are unauthenticated hints. Inspect the supervisor receipt, never adopt a claimed
            # result/commit. A notice while the attempt is active has not yet been reconciled.
            commit = notice['commit_sha']
            if ident != worker.get('notice_id') or commit != worker.get('commit'):
                if len(report['pending']) < limit:
                    report['pending'].append(ident)
            else:
                append(store, 'notice', task['id'], {'event': ident, 'worker': worker['id'], 'state': worker['state']})
                store.append_event('inbox.ack', task['id'], ident)
                report['handled'].append(ident)
        if len(report['handled']) >= limit:
            break
    return report


def apply_progress(task, observation):
    require(set(observation) == {'worker', 'state', 'sequence', 'quiet_ms'}
            and observation['state'] in {PROGRESS_OBSERVED, POSSIBLE_STALL}
            and type(observation['sequence']) is int and observation['sequence'] > 0
            and type(observation['quiet_ms']) is int and 0 <= observation['quiet_ms'] <= 900_000,
            'invalid progress observation')
    previous = task.get('progress')
    if previous and previous['worker'] == observation['worker']:
        require(previous['sequence'] < observation['sequence'] or (
            previous['sequence'] == observation['sequence'] and previous['state'] == PROGRESS_OBSERVED
            and observation['state'] == POSSIBLE_STALL), 'duplicate or stale progress observation')
    task['progress'] = observation


def launch_matches(record, facts, ident):
    return record and facts and facts.get('start_commit') and all(
        record.get(field) == expected for field, expected in (
            ('task_worktree', facts['path']), ('branch', facts['branch']),
            ('start_commit', facts['start_commit']), ('session_id', ident)))


def observe_progress(store, mandate, task, worker, quiet_seconds):
    from shipwright_worker import LEASE_NS, WorkerRefusal, boot_id, read_launch_record

    unknown = {'task': task['id'], 'worker': task.get('worker'), 'state': PROGRESS_UNKNOWN, 'published': False}
    if task['state'] not in {'RUNNING', 'REVIEWING'} or not worker or not worker.get('worktree'):
        return unknown
    ident = worker['id']

    def current():
        try:
            record = read_launch_record(mandate['repo'], ident)
        except WorkerRefusal:
            return None
        boot = boot_id()
        now = time.monotonic_ns()
        if (not launch_matches(record, worker['worktree'], ident) or record.get('finished')
                or record.get('execution') != worker.get('execution')
                or boot is None or record.get('heartbeat_boot') != boot or not record.get('progress')
                or not 0 <= now - record['heartbeat_ns'] < LEASE_NS):
            return None
        progress = record['progress']
        quiet_ms = (now - progress['last_ns']) // 1_000_000
        return (progress['sequence'], quiet_ms) if 0 <= quiet_ms <= task['timeout'] * 1000 else None

    initial = current()
    fresh = current() if initial is not None else None
    if fresh is None or initial[0] != fresh[0]:
        return unknown
    sequence, quiet_ms = fresh
    previous = task.get('progress')
    if not previous or previous['worker'] != ident:
        previous = None
    if previous and sequence < previous['sequence']:
        return unknown
    stalled = quiet_ms >= quiet_seconds * 1000
    if previous and previous['state'] == POSSIBLE_STALL and sequence > previous['sequence']:
        stalled = False  # Report resumption before opening another quiet episode.
    state = POSSIBLE_STALL if stalled else PROGRESS_OBSERVED
    if previous and sequence == previous['sequence'] and previous['state'] == POSSIBLE_STALL:
        state = POSSIBLE_STALL  # A longer configured interval does not close the same episode.
    observation = {'worker': ident, 'state': state, 'sequence': sequence, 'quiet_ms': quiet_ms}
    publish = not previous or (sequence, state) != (previous['sequence'], previous['state'])
    if publish:
        apply_progress(task, observation)
        append(store, 'progress', task['id'], observation)
    return {'task': task['id'], **observation, 'published': publish}


def observe_interruption(mandate, worker, timeout):
    from shipwright_worker import LEASE_NS, WorkerRefusal, boot_id, probe_process, read_launch_record, validate_worktree

    observation = {'process': 'unknown', 'worktree_observation': 'not recorded'}
    facts = worker.get('worktree')
    recorded = None
    if facts:
        try:
            record = read_launch_record(mandate['repo'], worker['id'])
            if launch_matches(record, facts, worker['id']):
                recorded = record
            elif record:
                observation['inspection'] = 'launch identity mismatch'
        except WorkerRefusal:
            observation['inspection'] = 'launch record refused'

    reason = None
    if recorded and 'heartbeat_ns' in recorded and recorded['heartbeat_boot'] == boot_id():
        age = time.monotonic_ns() - recorded['heartbeat_ns']
        if 0 <= age < LEASE_NS:
            return None
        if age >= LEASE_NS:
            if isinstance(recorded.get('finished'), str):
                reason = 'supervisor lease expired after exit; result not recorded'
            else:
                reason = 'supervisor heartbeat expired without durable terminal receipt'
    if reason is None:
        # Legacy or unverifiable clocks keep the old ambiguity threshold, never a death verdict.
        if time.time() <= worker['started'] + 5 * timeout + 60:
            return None
        reason = 'no durable terminal receipt'

    if facts:
        try:
            actual = validate_worktree(mandate['repo'], facts['path'])
            observation['worktree_observation'] = 'registered' if actual['branch'] == facts['branch'] else 'branch changed'
            observation['observed_commit'] = actual['commit']
        except WorkerRefusal:
            observation['worktree_observation'] = 'inspection refused'
    if recorded:
        raw_state = probe_process(recorded)
        observation['process'] = {'dead': 'group not observed', 'running': 'group observed; identity unverified',
                                  'finished': 'launcher recorded exit'}.get(raw_state, raw_state)
        if type(recorded.get('pid')) is int and 1 < recorded['pid'] < 2**31:
            observation['pid'] = recorded['pid']
        observation['session_id'] = worker['id']
    return {'reason': reason, **observation}


def quarantine(store, task, worker, observation):
    # A stale lease or an unproven stop means the writer may still be live, so the
    # repository keeps its exclusion until an evidenced confirmation releases it.
    repo = replay(store, initialized=False)[0].get(worker['mandate'], {}).get('repo')
    if task is not None:
        if task['state'] == 'CANCEL_REQUESTED':
            observation = {**observation, 'termination': 'CANCEL_UNCONFIRMED'}
        change(store, task, 'RECOVERY_REQUIRED', reason=observation['reason'])
    worker_change(store, worker, state='RECOVERY_REQUIRED', failure_kind='quiescence_unknown', **observation)
    if repo:
        record_hold(store, repo, worker, task, observation.get('reason') or 'execution not proven stopped')


def recover(store, mandates, tasks, workers):
    changed = []
    for worker in workers.values():
        task = tasks[worker['task']] if worker['task'] is not None else None
        if task is None:
            if worker['state'] not in {'DISPATCHED', 'RUNNING'}:
                continue
        elif task['worker'] != worker['id'] or task['state'] not in ATTEMPT_STATES - {'RECOVERY_REQUIRED'}:
            continue
        observation = observe_interruption(mandates[worker['mandate']], worker,
                                          task['timeout'] if task is not None else worker['timeout'])
        if observation is None:
            continue
        quarantine(store, task, worker, observation)
        changed.append(task['id'] if task is not None else worker['id'])
    return changed


def github_observation(repository, number, *, health=False):
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}', repository)
            and number > 0, 'invalid GitHub repository or PR number')
    if health:
        try:
            with tempfile.TemporaryFile() as output:
                subprocess.run(['gh', 'pr', 'view', str(number), '--repo', f'github.com/{repository}', '--json',
                                'number,url,state,headRefOid,baseRefOid,reviewDecision,statusCheckRollup'],
                               check=True, stdout=output, stderr=subprocess.DEVNULL, timeout=15)
                output.seek(0)
                raw = output.read(2_000_001)
            require(len(raw) <= 2_000_000, 'GitHub response exceeds limit')
            return decode(raw)
        except (OSError, subprocess.SubprocessError) as exc:
            raise FlowError('GitHub PR health unavailable') from exc

    def api(endpoint):
        try:
            result = subprocess.run(['gh', 'api', '--hostname', 'github.com', endpoint],
                                    check=True, capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError) as exc:
            raise FlowError('GitHub unavailable; use the local delivery report') from exc
        require(len(result.stdout) <= 2_000_000, 'GitHub response exceeds limit')
        return decode(result.stdout)

    try:
        pr = api(f'repos/{repository}/pulls/{number}')
        head, base = pr['head'], pr['base']
        require(pr['number'] == number and pr['state'] == 'open' and SHA.fullmatch(head['sha'])
                and SHA.fullmatch(base['sha']) and base['repo']['full_name'].casefold() == repository.casefold(),
                'GitHub PR identity mismatch')
        checks = api(f"repos/{repository}/commits/{head['sha']}/check-runs?per_page=100")
        ids = [{'id': item['id'], 'status': item['status'], 'conclusion': item['conclusion']}
               for item in checks['check_runs'] if item['head_sha'] == head['sha']]
        require(all(type(item['id']) is int and bounded_text(item['status'], 32) and (
            item['conclusion'] is None or bounded_text(item['conclusion'], 32)) for item in ids),
            'invalid GitHub check record')
        return {'url': f'https://github.com/{repository}/pull/{number}', 'number': number,
                'head': head['sha'], 'branch': head['ref'], 'base': base['sha'], 'base_branch': base['ref'],
                'checks': ids, 'checks_truncated': checks['total_count'] > len(ids),
                'review_comments': pr['review_comments']}
    except (KeyError, TypeError, AttributeError) as exc:
        raise FlowError('invalid GitHub observation') from exc


PR_CHECK_STATES = {'passing', 'failed', 'pending', 'cancelled', 'unknown'}
PR_REVIEW_STATES = {'APPROVED', 'CHANGES_REQUESTED', 'REVIEW_REQUIRED', ''}


def pr_binding(task):
    bound = task.get('pull_request')
    require(task['state'] == 'COMPLETED' and bound and bound['head'] == task['commit'],
            'PR monitoring requires an explicitly bound completed delivery')
    return {**{key: bound[key] for key in ('url', 'number', 'head', 'base')}, 'attempt_id': task['reviewer']}


def apply_pr_monitor(task, kind, record):
    require(pr_binding(task) == record['binding'], 'PR monitor binding changed')
    current = task.get('pr_monitor', {'serial': 0, 'enabled': False})
    if kind == 'flow.pr-monitor':
        require(set(record) == {'serial', 'enabled', 'binding'} and type(record['serial']) is int
                and record['serial'] == current['serial'] + 1 and type(record['enabled']) is bool,
                'invalid PR monitor ticket')
        task['pr_monitor'] = {**current, **record}
    else:
        require(set(record) == {'binding', 'serial', 'observation'} and current['enabled']
                and current['serial'] == record['serial'] and type(record['serial']) is int
                and current.get('observed_serial', 0) < record['serial'],
                'stale PR observation')
        current['observed_serial'] = record['serial']
        observed = record['observation']
        if observed == {'state': 'UNKNOWN'}:
            current['health_status'] = 'UNKNOWN'
        else:
            require(isinstance(observed, dict) and set(observed) == {'state', 'head', 'base', 'review', 'checks', 'findings'}
                    and observed['state'] in {'GREEN', 'ATTENTION', 'UNKNOWN', 'MERGED', 'CLOSED'}
                    and SHA.fullmatch(observed['head']) and SHA.fullmatch(observed['base'])
                    and observed['review'] in PR_REVIEW_STATES and observed['checks'].keys() == PR_CHECK_STATES
                    and all(type(n) is int and 0 <= n < 100 for n in observed['checks'].values())
                    and isinstance(observed['findings'], list)
                    and all(item in PR_CHECK_STATES | {'head-changed', 'base-changed', 'changes-requested', 'review-required'}
                            for item in observed['findings']), 'invalid PR health observation')
            current['health_status'] = observed['state']
            current['last_snapshot'] = observed
            if observed['state'] != 'UNKNOWN':
                current['last_conclusive'] = observed
    return task['pr_monitor']


def pr_health(raw, binding):
    unknown = {'state': 'UNKNOWN'}
    if not isinstance(raw, dict):
        return unknown
    url, number, head, base, state, review, checks = (raw.get(key) for key in (
        'url', 'number', 'headRefOid', 'baseRefOid', 'state', 'reviewDecision', 'statusCheckRollup'))
    if (type(number) is not int or number != binding['number'] or url != binding['url']
            or not all(isinstance(sha, str) and SHA.fullmatch(sha) for sha in (head, base))
            or state not in ('OPEN', 'MERGED', 'CLOSED') or review not in tuple(PR_REVIEW_STATES)
            or not isinstance(checks, list) or len(checks) >= 100):
        return unknown
    counts = {key: 0 for key in sorted(PR_CHECK_STATES)}
    for item in checks:
        if not isinstance(item, dict):
            return unknown
        if item.get('__typename') == 'CheckRun':
            status, conclusion = item.get('status'), item.get('conclusion')
            if status in ('QUEUED', 'IN_PROGRESS', 'WAITING', 'PENDING', 'REQUESTED') and conclusion in (None, ''):
                result = 'pending'
            elif status != 'COMPLETED':
                result = 'unknown'
            elif conclusion == 'SUCCESS':
                result = 'passing'
            elif conclusion == 'CANCELLED':
                result = 'cancelled'
            elif conclusion in ('FAILURE', 'TIMED_OUT', 'ACTION_REQUIRED', 'STARTUP_FAILURE', 'STALE'):
                result = 'failed'
            else:
                result = 'unknown'
        elif item.get('__typename') == 'StatusContext':
            result = {'SUCCESS': 'passing', 'ERROR': 'failed', 'FAILURE': 'failed',
                      'PENDING': 'pending', 'EXPECTED': 'pending'}.get(str(item.get('state')), 'unknown')
        else:
            return unknown
        counts[result] += 1
    findings = sorted(k for k in ('failed', 'cancelled', 'pending', 'unknown') if counts[k])
    if head != binding['head']:
        findings.append('head-changed')
    if base != binding['base']:
        findings.append('base-changed')
    if review in ('CHANGES_REQUESTED', 'REVIEW_REQUIRED'):
        findings.append(review.lower().replace('_', '-'))
    health = state if state != 'OPEN' else ('UNKNOWN' if not checks or counts['unknown'] or not review else (
        'ATTENTION' if findings else 'GREEN'))
    return {'state': health, 'head': head, 'base': base, 'review': review, 'checks': counts, 'findings': findings}


def monitor_pr(store, task_id, action):
    with store.transaction():
        _, tasks, _ = replay(store)
        task = only(tasks, task_id, 'task')
        binding = pr_binding(task)
        current = task.get('pr_monitor', {'serial': 0, 'enabled': False})
        require(action != 'refresh' or current['enabled'], 'PR observation policy is disabled')
        ticket = {'binding': binding, 'serial': current['serial'] + 1, 'enabled': action != 'disable'}
        apply_pr_monitor(task, 'flow.pr-monitor', ticket)
        append(store, 'pr-monitor', task_id, ticket)
        if action != 'refresh':
            return {'task': task_id, 'enabled': ticket['enabled']}

    match = re.fullmatch(r'https://github\.com/([^/]+/[^/]+)/pull/(\d+)', binding['url'])
    require(match and int(match[2]) == binding['number'], 'invalid bound GitHub PR')
    try:
        observed = pr_health(github_observation(match[1], binding['number'], health=True), binding)
    except FlowError:
        observed = {'state': 'UNKNOWN'}
    with store.transaction():
        _, tasks, _ = replay(store)
        task = tasks[task_id]
        current = task.get('pr_monitor')
        if task['state'] != 'COMPLETED' or pr_binding(task) != binding or not current or any(
                current.get(field) != ticket[field] for field in ticket):
            return {'task': task_id, 'state': 'SUPERSEDED', 'published': False}
        duplicate = (current.get('health_status') == observed['state'] and (
            observed == {'state': 'UNKNOWN'} or current.get('last_snapshot') == observed))
        if not duplicate:
            record = {'binding': binding, 'serial': ticket['serial'], 'observation': observed}
            apply_pr_monitor(task, 'flow.pr-health', record)
            append(store, 'pr-health', task_id, record)
        return {'task': task_id, **observed, 'published': not duplicate,
                'last_conclusive': current.get('last_conclusive')}


def costs(workers):
    totals = {}
    reported_usage = reported_cost = 0
    usd = []
    for worker in workers.values():
        usage, cost = worker.get('usage'), worker.get('cost')
        if usage:
            reported_usage += 1
            for key in ('input', 'output', 'cache_read', 'cache_write', 'total_tokens'):
                if key in usage:
                    totals[key] = totals.get(key, 0) + usage[key]
        if cost:
            reported_cost += 1
            usd.append(cost['amount'])
    return {'usage': totals or 'unknown', 'cost': {'amount': math.fsum(usd), 'currency': 'USD',
            'source': 'provider'} if usd else 'unknown', 'workers': len(workers),
            'unknown_usage_workers': len(workers) - reported_usage, 'unknown_cost_workers': len(workers) - reported_cost}


def capacity(tasks, workers):
    now = int(time.time())
    active = [row for row in workers.values() if row['state'] in ATTEMPT_STATES]
    queued = [task for task in tasks.values() if task['state'] in WAITABLE - {'BLOCKED'}]
    provider_waits, quarantine_age = [], []
    for task in tasks.values():
        current = workers.get(task.get('worker'), {})
        if (task['state'] in {'BLOCKED', 'REVIEW_PENDING', 'RETRY_PENDING'}
                and current.get('provider_refusal') and 'finished' in current):
            provider_waits.append(max(0, now - current['finished']))
    for row in active:
        if row['state'] == 'RECOVERY_REQUIRED' and (changed := seconds(row.get('updated'))) is not None:
            quarantine_age.append(max(0, now - changed))
    return {'slots': MAX_ACTIVE, 'active_slots': len(active), 'available_slots': max(0, MAX_ACTIVE - len(active)),
            'open_waits': sum(len(pending_waits(task)) for task in tasks.values()),
            'queued_tasks': len(queued), 'oldest_queued_seconds': max(
                (max(0, now - created) for task in queued if (created := seconds(task.get('updated'))) is not None),
                default=None),
            'provider_waits': len(provider_waits), 'oldest_provider_wait_seconds': max(provider_waits, default=None),
            'provider_contention_refusals': sum(row.get('provider_refusal') == 'contention' for row in workers.values()),
            'oldest_quarantine_seconds': max(quarantine_age, default=None),
            'verification_seconds': round(sum(row.get('verification_seconds', 0) for row in workers.values()), 3),
            'active_reservation_seconds': sum(max(0, now - row['started']) for row in active),
            'visible_cpus': getattr(os, 'process_cpu_count', os.cpu_count)()}


def metrics(mandates, tasks, workers):
    from shipwright_telemetry import outcome_rates

    totals = costs(workers)
    completed = sum(t['state'] == 'COMPLETED' for t in tasks.values())
    per_task = 'unknown'
    if completed and not totals['unknown_cost_workers'] and totals['cost'] != 'unknown':
        per_task = {**totals['cost'], 'amount': totals['cost']['amount'] / completed}
    return {'mandates': len(mandates), 'tasks': len(tasks), 'cost_per_completed_task': per_task,
            'capacity': capacity(tasks, workers),
            'rates': outcome_rates(tasks, workers, totals['unknown_cost_workers']),
            'task_states': {state: sum(t['state'] == state for t in tasks.values()) for state in TRANSITIONS},
            'retries': sum(max(0, t['attempt'] - 1) for t in tasks.values()),
            'workers': len(workers), 'worker_seconds': sum(max(0, w['finished'] - w['started'])
                 for w in workers.values() if 'finished' in w),
            'review_seconds': sum(max(0, w['finished'] - w['started']) for w in workers.values()
                                  if w['role'] == 'Reviewer' and 'finished' in w),
            'test_seconds': round(sum(test['seconds'] for t in tasks.values()
                                      for test in (t.get('evidence') or {}).get('tests', [])), 3),
            'queue_seconds': sum(max(0, w['started'] - int(datetime.fromisoformat(
                tasks[w['task']]['created'].replace('Z', '+00:00')).timestamp()))
                for w in workers.values() if w['task'] is not None and w['role'] == 'Ship'),
            'recovery_required': sum(w['state'] == 'RECOVERY_REQUIRED' for w in workers.values()),
            'execution_failures': sum(w['state'] in {'FAILED', 'RETRY_PENDING', 'BLOCKED'} for w in workers.values()),
            'routes': sorted({f"{w['provider']}/{w['model']}" for w in workers.values()}),
            **totals}


def configure(sub):
    repos = sub.add_parser('repo', help='registered repositories and their engineering profiles')
    repo_actions = repos.add_subparsers(dest='action', required=True)
    repo_add = repo_actions.add_parser('add', help='register a repository with a versioned profile')
    for name in ('id', 'path', 'profile'):
        repo_add.add_argument(name)
    repo_refresh = repo_actions.add_parser(
        'refresh', help='re-issue the profile of an already registered repository at its current HEAD')
    for name in ('id', 'profile'):
        repo_refresh.add_argument(name)
    repo_actions.add_parser('list', help='list registered repositories')
    repo_actions.add_parser('show', help='show one registered repository').add_argument('id')
    commands = sub.add_parser('mandate').add_subparsers(dest='action', required=True)
    create = commands.add_parser('create')
    for name in ('id', 'repository', 'plan'):
        create.add_argument(name)
    proposal = commands.add_parser('propose', help='use the configured Scout and Planner to draft a plan')
    for name in ('id', 'repository', 'objective'):
        proposal.add_argument(name)
    proposal.add_argument('--timeout', type=int, default=90)
    proposal.add_argument('--allow-model-calls', action='store_true')
    commands.add_parser('show').add_argument('id')
    approve = commands.add_parser('approve-plan')
    approve.add_argument('id')
    approve.add_argument('plan_sha')
    supervisor = sub.add_parser('supervisor').add_subparsers(dest='action', required=True)
    supervisor.add_parser('status')
    tick = supervisor.add_parser('run', help='run a bounded number of eligible stages')
    tick.add_argument('id')
    tick.add_argument('--iterations', type=int, default=1)
    tick.add_argument('--parallel', type=int, default=1, help='maximum concurrent stages in this invocation')
    tick.add_argument('--allow-model-calls', action='store_true', help='authorize configured provider calls')
    supervisor.add_parser('recover')
    supervisor.add_parser('brief', help='read a bounded approved task continuation brief').add_argument('id')
    progress = supervisor.add_parser('progress', help='record report-only progress for the current Pi attempt')
    progress.add_argument('id')
    progress.add_argument('--quiet-seconds', type=int, default=30)
    wait_open = supervisor.add_parser('wait-open', help='record an operator-owned non-gate wait')
    wait_open.add_argument('id')
    wait_open.add_argument('type', choices=WAIT_TYPES)
    for name in ('subject', 'owner', 'resolver', 'condition', 'evidence'):
        wait_open.add_argument(name)
    wait_open.add_argument('--deadline', type=int)
    for action in ('resolve', 'transfer'):
        wait_change = supervisor.add_parser('wait-' + action)
        wait_change.add_argument('id')
        wait_change.add_argument('wait_id')
        wait_change.add_argument('revision', type=int)
        wait_change.add_argument('resolver')
        for name in (('evidence',) if action == 'resolve' else ('owner', 'next_resolver')):
            wait_change.add_argument(name)
    reconcile_parser = supervisor.add_parser('reconcile')
    reconcile_parser.add_argument('--limit', type=int, default=50)
    watch = supervisor.add_parser('watch', help='wait for a new pending inbox notice, then exit')
    watch.add_argument('--after', type=int, default=0)
    watch.add_argument('--inspect-waits', action='store_true', help='wake for due open waits without resolving them')
    watch.add_argument('--interval', type=float, default=2)
    watch.add_argument('--seconds', type=int, default=30)
    for action in ('cancel', 'retry-blocked', 'confirm-stopped', 'authorize-tests', 'approve-delivery',
                   'delivery-status', 'prepare-pr'):
        command = supervisor.add_parser(action)
        command.add_argument('id')
        if action in {'authorize-tests', 'approve-delivery'}:
            command.add_argument('commit')
        if action == 'confirm-stopped':
            command.add_argument('worker_id')
            command.add_argument('--evidence', required=True,
                                 help='file recording the operator inspection that proves no writer remains')
            command.add_argument('--retry', action='store_true', help='explicitly allow a new attempt if budget remains')
    monitor = supervisor.add_parser('monitor-pr', help='opt in to read-only health observations of a bound PR')
    monitor.add_argument('id')
    monitor.add_argument('mode', choices=('enable', 'disable', 'refresh'))
    monitor.add_argument('--samples', type=int, default=1)
    monitor.add_argument('--interval', type=int, default=15)
    pr = supervisor.add_parser('record-pr', help='verify and record an existing GitHub PR; never push or merge')
    pr.add_argument('id')
    pr.add_argument('repository', help='GitHub OWNER/REPO')
    pr.add_argument('number', type=int)
    worker = sub.add_parser('worker').add_subparsers(dest='action', required=True)
    worker.add_parser('list')
    worker.add_parser('show').add_argument('id')
    sub.add_parser('metrics')
    sub.add_parser('costs')
    sub.add_parser('trace', help='export one task as local OTLP/JSON').add_argument('id')


COMMANDS = ('repo', 'mandate', 'supervisor', 'worker', 'metrics', 'costs', 'trace')


def command(store, args, inbox_state):
    if args.cmd == 'mandate' and args.action == 'propose':
        return propose(store, args)
    if args.cmd == 'supervisor' and args.action == 'run':
        require(args.allow_model_calls, 'live model calls require --allow-model-calls and passing provider preflight')
        require(1 <= args.iterations <= 20 and 1 <= args.parallel <= MAX_ACTIVE, 'invalid supervisor bounds')
        with store.transaction():
            mandates, tasks, workers = replay(store)
            recover(store, mandates, tasks, workers)
            reconcile(store, *inbox_state(store), 50)
        results = []
        with ThreadPoolExecutor(args.parallel) as pool:
            while len(results) < args.iterations:
                count = min(args.parallel, args.iterations - len(results))
                futures = [pool.submit(run_tick, type(store)(store.root), args.id) for _ in range(count)]
                batch = [future.result() for future in futures]
                results.extend(batch)
                if all(item.get('action') == 'idle' for item in batch):
                    break
        return results
    if args.cmd == 'supervisor' and args.action == 'watch':
        require(0 <= args.after and 1 <= args.interval <= 60 and 1 <= args.seconds <= 300, 'invalid watch bounds')
        deadline = time.monotonic() + args.seconds
        while True:
            with store.transaction(read_only=True):
                store.require_initialized()
                notices, acked = inbox_state(store)
                if args.inspect_waits:
                    _, tasks, _ = replay(store)
                    now = time.time()
                    due = [{'task': task['id'], 'wait_id': wait['id'], 'owner': wait['owner']}
                           for task in tasks.values() if task['state'] in WAITABLE for wait in pending_waits(task)
                           if wait['deadline'] is not None and wait['deadline'] <= now]
                    if due:
                        return {'wake': 'due_waits', 'sequence': args.after, 'waits': due[:50]}
            for ident, notice in notices.items():
                if ident not in acked and notice['sequence'] > args.after:
                    return {'wake': ident, 'sequence': notice['sequence']}
            left = deadline - time.monotonic()
            if left <= 0:
                return {'wake': None, 'sequence': args.after}
            time.sleep(min(left, args.interval))
    if args.cmd == 'supervisor' and args.action == 'monitor-pr':
        require(1 <= args.samples <= 5 and 15 <= args.interval <= 60
                and (args.mode == 'refresh' or args.samples == 1), 'invalid PR observation bounds')
        if args.samples == 1:
            return monitor_pr(store, args.id, args.mode)
        observations = []
        for i in range(args.samples):
            if i:
                time.sleep(args.interval)
            result = monitor_pr(store, args.id, args.mode)
            observations.append(result)
            if result['state'] in {'UNKNOWN', 'SUPERSEDED', 'MERGED', 'CLOSED'}:
                break
        return observations
    observed_pr = None
    if args.cmd == 'supervisor' and args.action == 'record-pr':
        # Ignore any failed network step rather than publishing a readiness result.
        observed_pr = github_observation(args.repository, args.number)
    read_only = (args.cmd in ('worker', 'metrics', 'costs', 'trace')
                 or (args.cmd == 'repo' and args.action in ('list', 'show'))
                 or args.action in ('show', 'status', 'brief'))
    with store.transaction(read_only=read_only):
        mandates, tasks, workers = replay(store)
        if args.cmd == 'mandate':
            if args.action == 'create':
                require(ID.fullmatch(args.id) and args.id not in mandates, 'invalid or duplicate mandate ID')
                repo, base = repo_base(args.repository)
                require_registered_repo(store, repo, base)
                return store_plan(store, args.id, repo, base, decode(read_input(args.plan, MAX_RECORD)))
            mandate = only(mandates, args.id, 'mandate')
            if args.action == 'show':
                return {**mandate, 'tasks': {k: t for k, t in tasks.items() if t['mandate'] == args.id}}
            require(args.plan_sha == mandate.get('plan_sha'), 'plan digest mismatch or proposal blocked')
            if not mandate['approved']:
                append(store, 'plan-approved', args.id, {'plan_sha': args.plan_sha})
            return {'mandate': args.id, 'approved': True}
        if args.cmd == 'repo':
            rows = registered(store)
            if args.action == 'add':
                return add_repo(store, args.id, args.path, args.profile)
            if args.action == 'refresh':
                return refresh_repo(store, args.id, args.profile)
            if args.action == 'list':
                return [{'id': row['id'], 'path': row['profile']['path'],
                         'platform': row['profile']['platform'],
                         'observed_at': row['profile']['observed_at']} for row in rows.values()]
            return only(rows, args.id, 'repository')
        if args.cmd == 'worker':
            return list(workers.values()) if args.action == 'list' else only(workers, args.id, 'worker')
        if args.cmd == 'metrics':
            return metrics(mandates, tasks, workers)
        if args.cmd == 'costs':
            return costs(workers)
        if args.cmd == 'trace':
            from shipwright_telemetry import task_milestones, task_telemetry

            task = only(tasks, args.id, 'task')
            return task_telemetry(mandates[task['mandate']], task,
                                  [w for w in workers.values() if w['task'] == task['id']],
                                  routes=configured_routes(),
                                  milestones=task_milestones(store.events(), task))
        if args.action == 'status':
            return {'mandates': sorted(mandates), 'tasks': {k: v['state'] for k, v in tasks.items()}}
        if args.action == 'reconcile':
            require(1 <= args.limit <= 100, 'limit must be between 1 and 100')
            return reconcile(store, *inbox_state(store), args.limit)
        if args.action == 'recover':
            return {'recovery_required': recover(store, mandates, tasks, workers)}
        if args.action == 'confirm-stopped' and args.id not in tasks:
            require(not args.retry, 'restart blocked proposals under a new mandate ID')
            worker = only(workers, args.worker_id, 'worker')
            require(worker['mandate'] == args.id and worker['task'] is None,
                    'confirm the exact recovery-required proposal worker')
            repo = mandates[worker['mandate']]['repo']
            from shipwright_worker import clear_custody
            reconcile_custody(store, repo, worker, None)
            record = exact_custody(store, repo, worker, None)
            if record['state'] == 'released':
                require(worker['state'] == 'CANCELLED', 'confirm the exact recovery-required proposal worker')
                store.after_commit(lambda: clear_custody(repo, args.worker_id))
                return {'mandate': args.id, 'state': worker['state'], 'idempotent': True}
            require(worker['state'] == 'RECOVERY_REQUIRED',
                    'confirm the exact recovery-required proposal worker')
            release_custody(store, repo, worker, None, args.evidence, operator_identity())
            worker_change(store, worker, state='CANCELLED', finished=int(time.time()))
            store.after_commit(lambda: clear_custody(repo, args.worker_id))
            return {'mandate': args.id, 'state': 'CANCELLED'}
        task = only(tasks, args.id, 'task')
        if args.action == 'brief':
            return continuation_brief(mandates[task['mandate']], task, workers)
        if args.action == 'progress':
            require(1 <= args.quiet_seconds <= 300, 'quiet interval must be between 1 and 300 seconds')
            return observe_progress(store, mandates[task['mandate']], task,
                                    workers.get(task.get('worker')), args.quiet_seconds)
        if args.action.startswith('wait-'):
            mode = args.action.removeprefix('wait-')
            record = {'provenance': 'local-operator'}
            if mode == 'open':
                record.update(id=uuid.uuid4().hex, attempt=task.get('worker'), **{
                    key: getattr(args, key) for key in ('type', 'subject', 'owner', 'resolver', 'condition', 'deadline')})
            else:
                record.update(id=args.wait_id, revision=args.revision, resolver=args.resolver)
            if mode == 'transfer':
                record.update(owner=args.owner, next_resolver=args.next_resolver)
            else:
                raw = read_input(args.evidence, MAX_RECORD)
                require(raw.strip(), 'wait evidence must not be empty')
                record['evidence'] = hashlib.sha256(raw).hexdigest()
            apply_wait(task, mode, record, datetime.now().astimezone().isoformat())
            append(store, args.action, task['id'], record)
            return {'task': task['id'], 'wait_id': record['id'], 'status': task['waits'][record['id']]['status'],
                    'revision': task['waits'][record['id']]['revision']}
        if args.action == 'authorize-tests':
            require(task['state'] == 'REVIEW_PENDING' and args.commit == task['commit'],
                    'test authorization requires the exact pending Ship commit')
            if task.get('tests_authorized') != args.commit:
                append(store, 'tests-authorized', task['id'], {'commit': args.commit})
            return {'task': task['id'], 'tests_authorized': args.commit}
        if args.action == 'retry-blocked':
            require(not repository_custody(store, mandates[task['mandate']]['repo']),
                    'repository custody is held; refusing retry')
            require(task['state'] == 'BLOCKED' and task['attempt'] < task['max_attempts'],
                    'retry requires a blocked task with attempts remaining')
            require(all(state == 'COMPLETED' for state in dependencies(task, tasks)),
                    'prerequisite tasks must be completed')
            change(store, task, 'RETRY_PENDING', reason='operator requested retry', retry_at=0)
        elif args.action == 'cancel':
            if task['state'] not in {'CANCEL_REQUESTED', 'RECOVERY_REQUIRED', 'CANCELLED'}:
                active = task['state'] in ATTEMPT_STATES
                change(store, task, 'CANCEL_REQUESTED' if active else 'CANCELLED', reason='operator cancellation')
                if active:
                    worker_change(store, workers[task['worker']], state='CANCEL_REQUESTED',
                                  termination='CANCEL_REQUESTED')
        elif args.action == 'confirm-stopped':
            worker = only(workers, args.worker_id, 'worker')
            require(task['worker'] == args.worker_id, 'confirm the exact recovery-required worker')
            repo = mandates[worker['mandate']]['repo']
            from shipwright_worker import clear_custody
            reconcile_custody(store, repo, worker, task)
            record = exact_custody(store, repo, worker, task)
            if record['state'] == 'released':
                require(worker['state'] == 'CANCELLED' and record.get('retry', False) == args.retry,
                        'confirm the exact recovery-required worker and original retry decision')
                store.after_commit(lambda: clear_custody(repo, args.worker_id))
                return {'task': task['id'], 'state': task['state'], 'idempotent': True}
            require(task['state'] == worker['state'] == 'RECOVERY_REQUIRED',
                    'confirm the exact recovery-required worker')
            target = 'CANCELLED'
            if args.retry:
                reviewing = worker['role'] == 'Reviewer'
                attempts = task['review_attempt'] if reviewing else task['attempt']
                require(attempts < task['max_attempts'], 'attempt budget exhausted')
                target = 'REVIEW_PENDING' if reviewing else 'RETRY_PENDING'
            digest = release_custody(store, repo, worker, task, args.evidence, operator_identity(), retry=args.retry)
            store.after_commit(lambda: clear_custody(repo, args.worker_id))
            change(store, task, target,
                   reason=f'operator confirmed no live writer; evidence {digest[:16]}; worktree retained',
                   retry_at=int(time.time()) + 2)
            termination = {'termination': 'CANCELLED'} if worker.get('termination') else {}
            worker_change(store, worker, state='CANCELLED', finished=int(time.time()), **termination)
        else:
            require(not repository_custody(store, mandates[task['mandate']]['repo']),
                    'repository custody is held; refusing delivery')
            require(task['state'] in {'DELIVERY_READY', 'COMPLETED'} and task.get('evidence') and task.get('review'),
                    'delivery requires successful tests and independent review')
            if args.action == 'approve-delivery':
                require(args.commit == task['commit'], 'delivery commit mismatch')
            if not verify_delivery(task, task['evidence'], task['review']):
                change(store, task, 'STALE', reason='reviewed worktree no longer matches delivery')
            elif args.action == 'approve-delivery' and task['state'] == 'DELIVERY_READY':
                change(store, task, 'COMPLETED', completed=int(time.time()))
            elif args.action in {'prepare-pr', 'record-pr'}:
                require(task['state'] == 'COMPLETED', 'explicit delivery approval required')
                mandate = mandates[task['mandate']]
                if observed_pr is not None:
                    require(observed_pr['branch'] == task['worktree']['branch'], 'GitHub PR branch mismatch')
                    previous = task.get('pull_request')
                    require(previous is None or previous['url'] == observed_pr['url'], 'task already bound to another PR')
                    if observed_pr['head'] != task['commit'] or observed_pr['base'] != mandate['base']:
                        change(store, task, 'STALE', reason='GitHub head or base no longer matches delivery',
                               pull_request=observed_pr)
                    elif observed_pr != previous:
                        append(store, 'pr', task['id'], observed_pr)
                    return {'task': task['id'], 'state': task['state'], 'pull_request': observed_pr}
                require(repo_base(mandate['repo'])[1] == mandate['base'], 'local base moved since plan approval')
                return {'task': task['id'], 'state': 'LOCAL_DELIVERY_READY', 'commit': task['commit'],
                        'branch': task['worktree']['branch'], 'base_commit': mandate['base'],
                        'evidence_id': task['evidence']['evidence_id'],
                        'reviewer': task['reviewer'], 'remote_state': 'not checked'}
        return {'task': task['id'], 'state': task['state'], 'commit': task.get('commit')}
