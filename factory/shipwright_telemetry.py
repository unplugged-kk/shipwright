# SPDX-License-Identifier: Apache-2.0
"""Read-only OTLP/JSON projection. No exporter, collector, or execution authority."""
from datetime import datetime
import hashlib
import json
import math
import re

BILLING_LIMIT = 10**9
MAX_OTLP_SECOND = (2**64 - 1) // 10**9


def identifier(*parts, size=32):
    return hashlib.sha256('\0'.join(str(part) for part in parts).encode('utf-8')).hexdigest()[:size]


def task_trace(mandate, task):
    return identifier(mandate['repo'], task['id'], task.get('created'), mandate.get('plan_sha'))


def execution_identity(trace_id, attempt_id, role):
    stages = (role, 'verification') if role == 'reviewer' else (role,)
    return {'version': 1, 'trace_id': trace_id, 'attempt_id': attempt_id,
            'stage_ids': {name: identifier(trace_id, attempt_id, name, size=16) for name in stages}}


def valid_execution(execution, attempt_id, role):
    if not isinstance(execution, dict) or type(execution.get('version')) is not int:
        return False
    trace = execution.get('trace_id')
    return (isinstance(trace, str) and re.fullmatch(r'[0-9a-f]{32}', trace) is not None
            and isinstance(attempt_id, str) and re.fullmatch(r'[0-9a-f]{32}', attempt_id) is not None
            and execution == execution_identity(trace, attempt_id, role))


def seconds(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            value = int(parsed.timestamp()) if parsed.tzinfo else None
        except (ValueError, OSError, OverflowError):
            return None
    return value if type(value) is int and 0 <= value < MAX_OTLP_SECOND else None


def nano(value):
    return str(value * 10**9)


def attributes(values):
    types = {str: 'stringValue', bool: 'boolValue', int: 'intValue', float: 'doubleValue'}
    return [{'key': key, 'value': {types[type(value)]: str(value) if type(value) is int else value}}
            for key, value in values.items() if type(value) in types]


def text_identifier(value):
    if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', value):
        return value
    return None


def worker_attributes(worker, attempt, routes):
    tree = worker.get('worktree')
    path = tree.get('path') if isinstance(tree, dict) else None
    attrs = {'pi.worker.id': worker['id'], 'pi.worker.role': worker['role'],
             'pi.lifecycle.state': worker['state'], 'pi.worker.attempt': attempt,
             'pi.commit': text_identifier(worker.get('commit')),
             'pi.worktree.id': identifier(path) if isinstance(path, str) else None}
    execution = worker.get('execution')
    role = worker['role'].lower()
    if valid_execution(execution, worker['id'], role):
        attrs.update({'pi.attempt.id': execution['attempt_id'], 'pi.stage.id': execution['stage_ids'][role],
                      'pi.verification.stage.id': execution['stage_ids'].get('verification')})
    route = worker.get('provider'), worker.get('model')
    if all(isinstance(part, str) for part in route) and route in routes:
        attrs.update({'gen_ai.provider.name': route[0], 'gen_ai.request.model': route[1]})
    usage = worker.get('usage')
    for field in ('input', 'output'):
        count = usage.get(field) if isinstance(usage, dict) else None
        if type(count) is int and 0 <= count <= 10**10:
            attrs[f'gen_ai.usage.{field}_tokens'] = count
    tools = worker.get('tool_execution_count')
    if type(tools) is int and 0 <= tools <= 10**10:
        attrs['pi.tool_execution_count'] = tools
    cost = worker.get('cost')
    amount = cost.get('amount') if isinstance(cost, dict) else None
    billed = (type(amount) in (int, float) and 0 <= amount <= BILLING_LIMIT
              and math.isfinite(amount) and cost.get('source') == 'provider' and cost.get('currency') == 'USD')
    attrs['pi.cost.known'] = billed
    if billed:
        attrs.update({'pi.cost.usd': float(amount), 'pi.cost.source': 'provider'})
    failure = worker.get('failure_kind')
    if failure in ('launch_refused', 'quiescence_unknown', 'review_rejected', 'review_unavailable',
                   'verification', 'ship_execution', 'provider_error', 'timeout', 'output_limit'):
        attrs['pi.failure.kind'] = failure
    return attrs


def task_milestones(events, task):
    """Project fixed event names from the same replay-validated store snapshot."""
    states = {'RECOVERY_REQUIRED': 'recovery.required', 'REVIEW_PENDING': 'review.pending',
              'DELIVERY_READY': 'delivery.ready', 'COMPLETED': 'delivery.completed'}
    state, result = None, []
    attempts, emitted = {}, set()
    for row in events:
        kind, ident = row['kind'], row['task_id']
        if ident == task['mandate'] and kind in ('flow.mandate', 'flow.plan-approved'):
            name = 'plan.created' if kind == 'flow.mandate' else 'plan.approved'
        elif ident == task['id'] and kind == 'flow.tests-authorized':
            name = 'tests.authorized'
        elif ident == task['id'] and kind in {'flow.pr', 'flow.pr-monitor', 'flow.pr-health'}:
            record = json.loads(row['detail'])
            if kind == 'flow.pr':
                name = 'delivery.pr_recorded'
            elif kind == 'flow.pr-monitor':
                name = 'delivery.pr_monitor_enabled' if record.get('enabled') else 'delivery.pr_monitor_disabled'
            else:
                pr_state = (record.get('observation') or {}).get('state')
                name = 'delivery.pr_healthy' if pr_state == 'GREEN' else 'delivery.pr_not_green'
        elif kind == 'flow.worker':
            record = json.loads(row['detail'])
            if record.get('task') != task['id']:
                continue
            attempts[ident] = record.get('execution')
            name = {'CANCEL_REQUESTED': 'cancel.requested', 'TERMINATION_ATTEMPTED': 'cancel.termination_attempted',
                    'CANCELLED': 'cancel.cancelled', 'CANCEL_UNCONFIRMED': 'cancel.unconfirmed',
                    'CANCELLED_BEFORE_LAUNCH': 'cancel.before_launch'}.get(record.get('termination'))
            if record.get('role') == 'Reviewer' and record.get('verification') == 'LAUNCHED':
                if (ident, 'tests.launched') not in emitted:
                    emitted.add((ident, 'tests.launched'))
                    result.append(('tests.launched', row['ts']))
            if name:
                if (ident, name) in emitted:
                    continue
                emitted.add((ident, name))
        elif kind == 'flow.custody':
            record = json.loads(row['detail'])
            if (ident not in attempts or record.get('worker') != ident or record.get('task') != task['id']
                    or record.get('execution') != attempts[ident]):
                continue
            name = {'held': 'custody.held', 'released': 'custody.released'}.get(record.get('state'))
        elif ident == task['id'] and kind == 'flow.task':
            record = json.loads(row['detail'])
            next_state = record['state']
            if record.get('evidence'):
                result.append(('tests.evidence_recorded', row['ts']))
            if record.get('review'):
                result.append(('review.evidence_recorded', row['ts']))
            name = states.get(next_state) if next_state != state else None
            state = next_state
        else:
            continue
        if name:
            result.append((name, row['ts']))
    return result


def outcome_rates(tasks, workers, unknown_cost_workers):
    def rate(count, total):
        return {'count': count, 'total': total, 'rate': count / total if total else None}

    reviews = [worker for worker in workers.values() if worker['role'] == 'Reviewer' and 'finished' in worker]
    return {'task_success': rate(sum(t['state'] == 'COMPLETED' for t in tasks.values()), len(tasks)),
            'task_failure': rate(sum(t['state'] == 'FAILED' for t in tasks.values()), len(tasks)),
            'task_retry': rate(sum(t['attempt'] > 1 or t.get('review_attempt', 0) > 1 for t in tasks.values()),
                               len(tasks)),
            'review_rejection': rate(sum(w.get('failure_kind') == 'review_rejected' for w in reviews), len(reviews)),
            'recovery_required': rate(sum(w['state'] == 'RECOVERY_REQUIRED' for w in workers.values()), len(workers)),
            'unknown_cost': rate(unknown_cost_workers, len(workers))}


def task_telemetry(mandate, task, workers, *, routes=(), milestones=()):
    """Return export request bodies for one replay-validated task, not a live trace."""
    resource = {'attributes': attributes({'service.name': 'shipwright'})}
    scope = {'name': 'pi.factory.journal', 'version': '1'}
    trace_id = task_trace(mandate, task)
    root_id = identifier(trace_id, 'task', size=16)
    logs, spans = [], []

    def log(name, span_id, tick, fields):
        row = {'traceId': trace_id, 'body': {'stringValue': name}, 'attributes': attributes(fields)}
        if span_id:
            row['spanId'] = span_id
        if tick is not None:
            row['timeUnixNano'] = nano(tick)
        logs.append(row)

    def span(name, span_id, start, end, fields, parent=None):
        if start is None or end is None or start > end:
            return False
        row = {'traceId': trace_id, 'spanId': span_id, 'name': name, 'kind': 1,
               'startTimeUnixNano': nano(start), 'endTimeUnixNano': nano(end), 'attributes': attributes(fields)}
        if parent:
            row['parentSpanId'] = parent
        spans.append(row)
        return True

    common = {'pi.task.id': task['id'], 'pi.repository.id': identifier(mandate['repo'])}
    task_fields = {**common, 'pi.lifecycle.state': task['state'], 'pi.plan.approved': mandate['approved'],
                   'pi.plan.sha': text_identifier(mandate.get('plan_sha')), 'pi.commit': text_identifier(task.get('commit')),
                   'pi.recovery.count': sum(name == 'recovery.required' for name, _ in milestones)}
    created, updated = seconds(task.get('created')), seconds(task.get('updated'))
    terminal = task['state'] in {'COMPLETED', 'FAILED', 'CANCELLED', 'STALE'}
    root_present = terminal and span('pi.task', root_id, created, updated, task_fields)
    log('pi.task.state', root_id if root_present else None, updated, task_fields)
    for name, tick in milestones:
        log('pi.' + name, root_id if root_present else None, seconds(tick), common)
    attempts = {}
    # Replay preserves first reservation order, including attempts started in the same second.
    for worker in workers:
        role = worker['role']
        attempts[role] = attempts.get(role, 0) + 1
        fields = {**common, **worker_attributes(worker, attempts[role], routes)}
        sid = identifier(trace_id, worker['id'], size=16)
        start, end = seconds(worker.get('started')), seconds(worker.get('finished'))
        observed_end = worker['state'] != 'RECOVERY_REQUIRED' and worker.get('failure_kind') != 'quiescence_unknown'
        present = observed_end and span(
            'pi.worker', sid, start, end, fields, root_id if root_present else None)
        log('pi.worker.state', sid if present else None, end if present else start, fields)
        if present and type(worker.get('verification_seconds')) in (int, float):
            # Verification is a distinct stage with its own measured duration, not a
            # hidden part of the worker span.
            log('pi.verification.completed', sid, end, {**fields,
                                                       'pi.verification.seconds': worker['verification_seconds']})
    return {'traces': {'resourceSpans': [{'resource': resource, 'scopeSpans': [{'scope': scope, 'spans': spans}]}]},
            'logs': {'resourceLogs': [{'resource': resource, 'scopeLogs': [{'scope': scope, 'logRecords': logs}]}]}}
