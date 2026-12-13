#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Hermetic tests for the pre-dispatch subscription guards.


No provider is contacted and no credential is real: every HTTP exchange is a
canned response or loopback fixture, and every credential is a temporary fake. The point of these tests is that a refusal is fail-closed:
missing, null, boolean, negative or non-finite numbers, a malformed body, an
unexpected schema, a wrong account, a non-GOAT plan, an exhausted window, a
redirect, a 401, a timeout or a network error must each block the dispatch rather
than be read as "zero remaining".
"""
import os as _os  # fixture: the adapter reads its permitted account from config
_os.environ.setdefault('SHIPWRIGHT_PERMITTED_ACCOUNT', 'example-org')
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shipwright_provider_codex as codex  # noqa: E402
import shipwright_providers as providers  # noqa: E402
import shipwright_quota as quota  # noqa: E402
import shipwright_worker as worker  # noqa: E402


def registry():
    return providers.registry()


def route(role='scout', high_risk=False):
    return registry().route(role, high_risk=high_risk)


def guarded(**kwargs):
    return registry().guard(route(), **kwargs)

TOKEN = 'oat-this-must-never-be-logged-4f1c'
ACCOUNT = {'org': {'login': 'example-org', 'id': 'org-1'}, 'user': {'userName': 'example-org'}}
CREDITS = {'credits': {'monthlyCredits': 250, 'purchasedCredits': 0, 'freeCredits': 5},
           'windowLimits': {'fiveHour': {'used': 10, 'cap': 100, 'resetAt': 1},
                            'weekly': {'used': 100, 'cap': 1000, 'resetAt': 2}}}
SUBSCRIPTION = {'data': {'planId': 'goat-monthly', 'status': 'active',
                         'currentPeriodStart': 1, 'currentPeriodEnd': 2}}
SUMMARY = {'totalCost': 1.25, 'totalCount': 10, 'totalTokens': 1000}
PATHS = {quota.WHOAMI: 'whoami', quota.CREDITS: 'credits',
         quota.SUBSCRIPTIONS: 'subscription', quota.SUMMARY: 'summary'}


class Transport:
    """Canned JSON per endpoint. Records requests so tests can assert on them."""

    def __init__(self, **overrides):
        self.payloads = {'whoami': ACCOUNT, 'credits': CREDITS,
                         'subscription': SUBSCRIPTION, 'summary': SUMMARY}
        self.payloads.update(overrides)
        self.calls = []

    def __call__(self, url, headers, timeout=15.0):
        self.calls.append({'url': url, 'headers': dict(headers), 'timeout': timeout})
        name = PATHS[urllib.parse.urlsplit(url).path]
        payload = self.payloads[name]
        if isinstance(payload, bytes):
            return url, 200, payload
        if isinstance(payload, tuple):
            return payload if len(payload) == 3 else (url, *payload)
        return url, 200, json.dumps(payload).encode()


class Harness(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.agent = self.root / 'agent'
        self.agent.mkdir()
        self.write_credentials()
        self.attestation = self.agent / 'factory' / 'billing-attestation.json'
        self.write_attestation()
        self.transport = Transport()

    def write_credentials(self, **entries):
        data = entries or {
            'commandcode': {'type': 'oauth', 'access': TOKEN, 'refresh': 'r', 'expires': 1},
            'openai-codex': {'type': 'oauth', 'access': TOKEN, 'refresh': 'r', 'expires': 1},
        }
        (self.agent / 'auth.json').write_text(json.dumps(data), encoding='utf-8')

    def write_attestation(self, **overrides):
        body = {'auto_topup_disabled': True, 'account': 'example-org',
                'operator': 'operator@example.invalid', 'attested_at': '2026-12-11T00:00:00Z'}
        body.update(overrides)
        self.attestation.parent.mkdir(parents=True, exist_ok=True)
        self.attestation.write_text(json.dumps(body), encoding='utf-8')

    def snapshot(self, **kwargs):
        return quota.commandcode_snapshot(directory=self.agent, transport=self.transport, **kwargs)

    def require(self, **kwargs):
        return quota.require_commandcode(directory=self.agent, transport=self.transport,
                                         attestation=self.attestation, **kwargs)

    def refused(self, pattern, **kwargs):
        with self.assertRaises(quota.QuotaRefusal) as raised:
            self.require(**kwargs)
        self.assertIn(pattern, str(raised.exception))
        self.assertNotIn(TOKEN, str(raised.exception))
        return raised.exception

    def refused_snapshot(self, pattern, **kwargs):
        with self.assertRaises(quota.QuotaRefusal) as raised:
            self.snapshot(**kwargs)
        self.assertIn(pattern, str(raised.exception))
        self.assertNotIn(TOKEN, str(raised.exception))
        return raised.exception


class QuotaAccepted(Harness):
    def test_active_goat_account_with_included_credits_is_accepted(self):
        snapshot = self.require()
        self.assertEqual(snapshot['account'], 'example-org')
        self.assertEqual(snapshot['plan'], 'goat-monthly')
        self.assertEqual(snapshot['monthly_credits'], '250')
        self.assertEqual(snapshot['purchased_credits'], '0')
        self.assertEqual(snapshot['free_credits'], '5')
        self.assertEqual(snapshot['windows']['fiveHour']['used'], '10')
        self.assertEqual(snapshot['windows']['weekly']['cap'], '1000')
        self.assertEqual(snapshot['attestation']['auto_topup_disabled'], True)

    def test_credits_are_exact_decimals_not_floats(self):
        credits = json.loads(json.dumps(CREDITS))
        credits['credits'].update(monthlyCredits='0.1', freeCredits='0.2')
        self.transport.payloads['credits'] = credits
        snapshot = self.snapshot()
        # 0.1 + 0.2 in binary floats is not 0.3; the module never sums in floats.
        self.assertEqual(snapshot['monthly_credits'], '0.1')
        self.assertEqual(snapshot['free_credits'], '0.2')
        self.assertEqual(quota.parse_credits(credits)['monthly'], quota.Decimal('0.1'))

    def test_free_credits_are_reported_separately_from_monthly_balance(self):
        credits = json.loads(json.dumps(CREDITS))
        credits['credits']['freeCredits'] = 40
        self.transport.payloads['credits'] = credits
        snapshot = self.snapshot()
        self.assertEqual(snapshot['free_credits'], '40')
        self.assertEqual(snapshot['monthly_credits'], '250')

    def test_every_request_is_the_pinned_host_bounded_and_bearer_authenticated(self):
        self.require(timeout=9.0)
        self.assertTrue(self.transport.calls)
        for call in self.transport.calls:
            self.assertTrue(call['url'].startswith(quota.API_BASE))
            self.assertEqual(call['headers']['Authorization'], f'Bearer {TOKEN}')
            self.assertEqual(call['timeout'], 9.0)
        self.assertIn('orgId=org-1', self.transport.calls[1]['url'])

    def test_unavailable_usage_summary_is_unknown_cost_not_zero(self):
        self.transport.payloads['summary'] = (500, b'unavailable')
        snapshot = self.snapshot()
        self.assertIsNone(snapshot['usage'])
        self.assertEqual(snapshot['cost'], 'unknown')
        self.assertNotEqual(snapshot['cost'], '0')

    def test_quota_is_refetched_on_every_call(self):
        self.require()
        first = len(self.transport.calls)
        self.require()
        self.assertEqual(len(self.transport.calls), first * 2)


class QuotaRefused(Harness):
    def test_wrong_account_is_refused(self):
        self.transport.payloads['whoami'] = {'org': {'login': 'someoneElse', 'id': 'org-2'}}
        self.refused('not the permitted account')

    def test_missing_account_identity_is_refused(self):
        self.transport.payloads['whoami'] = {'org': {}, 'user': {}}
        self.refused('account identity is missing')

    def test_inactive_subscription_is_refused(self):
        self.transport.payloads['subscription'] = {
            'data': {**SUBSCRIPTION['data'], 'status': 'past_due'}}
        self.refused('is not active')

    def test_non_goat_subscription_is_refused(self):
        self.transport.payloads['subscription'] = {
            'data': {**SUBSCRIPTION['data'], 'planId': 'pro-monthly'}}
        self.refused('not an active GOAT plan')

    def test_unknown_subscription_shape_is_refused(self):
        self.transport.payloads['subscription'] = {'plan': 'goat'}
        self.refused('subscription data is missing')

    def test_zero_monthly_balance_is_refused(self):
        credits = json.loads(json.dumps(CREDITS))
        credits['credits']['monthlyCredits'] = 0
        self.transport.payloads['credits'] = credits
        self.refused('monthly subscription credits are exhausted')

    def test_positive_purchased_credits_are_refused(self):
        credits = json.loads(json.dumps(CREDITS))
        credits['credits']['purchasedCredits'] = 5
        self.transport.payloads['credits'] = credits
        self.refused('purchased credits are not zero')

    def test_missing_purchased_credit_field_is_refused_not_zeroed(self):
        credits = json.loads(json.dumps(CREDITS))
        del credits['credits']['purchasedCredits']
        self.transport.payloads['credits'] = credits
        self.refused('credits.purchasedCredits is missing')

    def test_missing_monthly_credit_field_is_refused(self):
        credits = json.loads(json.dumps(CREDITS))
        del credits['credits']['monthlyCredits']
        self.transport.payloads['credits'] = credits
        self.refused('credits.monthlyCredits is missing')

    def test_missing_free_credit_field_is_refused(self):
        credits = json.loads(json.dumps(CREDITS))
        del credits['credits']['freeCredits']
        self.transport.payloads['credits'] = credits
        self.refused('credits.freeCredits is missing')

    def test_missing_five_hour_limit_is_refused(self):
        credits = json.loads(json.dumps(CREDITS))
        del credits['windowLimits']['fiveHour']
        self.transport.payloads['credits'] = credits
        self.refused('windowLimits.fiveHour is missing')

    def test_missing_weekly_limit_is_refused(self):
        credits = json.loads(json.dumps(CREDITS))
        del credits['windowLimits']['weekly']
        self.transport.payloads['credits'] = credits
        self.refused('windowLimits.weekly is missing')

    def test_exhausted_five_hour_window_is_refused(self):
        credits = json.loads(json.dumps(CREDITS))
        credits['windowLimits']['fiveHour'].update(used=100, cap=100)
        self.transport.payloads['credits'] = credits
        self.refused('fiveHour limit is exhausted')

    def test_exhausted_weekly_window_is_refused(self):
        credits = json.loads(json.dumps(CREDITS))
        credits['windowLimits']['weekly'].update(used=1000, cap=1000)
        self.transport.payloads['credits'] = credits
        self.refused('weekly limit is exhausted')

    def test_zero_cap_window_is_refused(self):
        credits = json.loads(json.dumps(CREDITS))
        credits['windowLimits']['fiveHour'].update(used=0, cap=0)
        self.transport.payloads['credits'] = credits
        self.refused('cap is not a positive limit')

    def test_negative_credit_is_refused(self):
        credits = json.loads(json.dumps(CREDITS))
        credits['credits']['freeCredits'] = -1
        self.transport.payloads['credits'] = credits
        self.refused('not a non-negative finite amount')

    def test_boolean_null_and_garbage_credits_are_refused(self):
        for value, pattern in ((True, 'is not a credit amount'),
                               (None, 'is not a credit amount'),
                               ('lots', 'is not a decimal number'),
                               ([], 'is not a credit amount'),
                               ({}, 'is not a credit amount')):
            with self.subTest(value=value):
                credits = json.loads(json.dumps(CREDITS))
                credits['credits']['monthlyCredits'] = value
                self.transport.payloads['credits'] = credits
                self.refused(pattern)

    def test_non_finite_credits_are_refused(self):
        for literal in ('NaN', 'Infinity', '-Infinity'):
            with self.subTest(literal=literal):
                payload = json.dumps(CREDITS).replace('"monthlyCredits": 250',
                                                      f'"monthlyCredits": {literal}')
                self.transport.payloads['credits'] = payload.encode()
                self.refused('is not finite')

    def test_malformed_json_is_refused(self):
        self.transport.payloads['credits'] = b'{"credits": '
        self.refused('malformed JSON')

    def test_non_object_json_is_refused(self):
        self.transport.payloads['whoami'] = [1, 2, 3]
        self.refused('whoami response is missing or is not an object')

    def test_unexpected_schema_is_refused(self):
        self.transport.payloads['credits'] = {'data': {'credits': {'monthlyCredits': 5}}}
        self.refused('credits is missing')

    def test_manual_rounding_schema_drift_is_refused(self):
        self.transport.payloads['credits'] = {
            'credits': {'monthlyCredits': 250, 'purchasedCredits': 0, 'freeCredits': 5,
                        'windowLimits': {'5h': {'used': 1, 'cap': 2}, '1w': {'used': 1, 'cap': 2}}}}
        self.refused('windowLimits is missing')

    def test_http_401_and_403_are_refused(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.transport.payloads['credits'] = (status, b'denied')
                self.refused(f'rejected the credential ({status})')

    def test_other_http_status_is_refused(self):
        self.transport.payloads['credits'] = (503, b'b' * 8)
        self.refused('returned HTTP 503')

    def test_redirect_off_the_pinned_host_is_refused(self):
        self.transport.payloads['credits'] = ('https://evil.example/x', 200,
                                              json.dumps(CREDITS).encode())
        self.refused('redirected off')

    def test_oversized_response_is_refused(self):
        self.transport.payloads['credits'] = b'x' * (quota.MAX_BYTES + 1)
        self.refused('exceeded')

    def test_missing_credential_store_is_refused(self):
        (self.agent / 'auth.json').unlink()
        self.refused('no Pi credential store')

    def test_non_oauth_credential_is_refused(self):
        self.write_credentials(commandcode={'type': 'api_key', 'access': TOKEN})
        self.refused('not an oauth credential')

    def test_empty_access_credential_is_refused(self):
        self.write_credentials(commandcode={'type': 'oauth', 'access': '  '})
        self.refused('no usable access field')

    def test_api_key_environment_variables_are_not_a_credential_source(self):
        self.write_credentials(commandcode={'type': 'api_key', 'access': TOKEN})
        with patch.dict(os.environ, {'COMMAND_CODE_API_KEY': TOKEN, 'COMMANDCODE_API_KEY': TOKEN}):
            self.refused('not an oauth credential')


class Attestation(Harness):
    def test_missing_attestation_is_refused_before_any_request(self):
        self.attestation.unlink()
        self.refused('operator attestation is required')
        self.assertEqual(self.transport.calls, [])

    def test_attestation_must_affirm_auto_topup_disabled(self):
        self.write_attestation(auto_topup_disabled=False)
        self.refused('auto_topup_disabled true')
        self.assertEqual(self.transport.calls, [])

    def test_attestation_boolean_must_be_a_real_boolean(self):
        self.write_attestation(auto_topup_disabled='true')
        self.refused('auto_topup_disabled true')

    def test_attestation_for_another_account_is_refused(self):
        self.write_attestation(account='someoneElse')
        self.refused('not the permitted account')

    def test_attestation_without_operator_provenance_is_refused(self):
        self.write_attestation(operator='')
        self.refused('attestation operator is missing')

    def test_relative_attestation_override_is_refused(self):
        with patch.dict(os.environ, {quota.ATTESTATION_ENV: 'relative.json'}):
            with self.assertRaises(quota.QuotaRefusal) as raised:
                quota.require_commandcode(directory=self.agent, transport=self.transport)
        self.assertIn(f'{quota.ATTESTATION_ENV} must be an absolute path', str(raised.exception))

    def test_relative_agent_directory_is_refused(self):
        with patch.dict(os.environ, {'PI_CODING_AGENT_DIR': 'relative/agent'}):
            with self.assertRaises(quota.QuotaRefusal):
                quota.commandcode_snapshot(transport=self.transport)


class TransportErrors(Harness):
    def test_network_failure_is_refused(self):
        with patch('urllib.request.OpenerDirector.open', side_effect=urllib.error.URLError('no route')):
            with self.assertRaises(quota.QuotaRefusal) as raised:
                providers.https_transport('https://api.commandcode.ai/alpha/whoami', {})
        self.assertIn('provider request failed', str(raised.exception))

    def test_timeout_is_refused(self):
        with patch('urllib.request.OpenerDirector.open', side_effect=TimeoutError('timed out')):
            with self.assertRaises(quota.QuotaRefusal) as raised:
                providers.https_transport('https://api.commandcode.ai/alpha/whoami', {})
        self.assertIn('provider request failed', str(raised.exception))

    def test_http_error_status_is_returned_not_raised(self):
        error = urllib.error.HTTPError('https://api.commandcode.ai/x', 401, 'no', {}, None)
        error.read = lambda *a, **k: b''
        with patch('urllib.request.OpenerDirector.open', side_effect=error):
            self.assertEqual(providers.https_transport('https://api.commandcode.ai/x', {})[1], 401)
        self.assertTrue(error.closed)

    def test_healthy_response_is_parsed(self):
        response = unittest.mock.MagicMock()
        response.geturl.return_value = 'https://api.commandcode.ai/alpha/whoami'
        response.status = 200
        response.read.return_value = json.dumps(ACCOUNT).encode()
        response.__enter__ = lambda self_: self_
        response.__exit__ = lambda *a: None
        with patch('urllib.request.OpenerDirector.open', return_value=response):
            self.assertEqual(providers.https_transport('https://api.commandcode.ai/alpha/whoami', {})[1:],
                             (200, json.dumps(ACCOUNT).encode()))


    def test_redirect_is_returned_without_forwarding_the_credential(self):
        seen = []

        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                seen.append((self.path, self.headers.get('Authorization') is not None))
                self.send_response(302 if self.path == '/begin' else 200)
                if self.path == '/begin':
                    self.send_header('Location', f'http://localhost:{self.server.server_port}/redirected')
                self.end_headers()

        with HTTPServer(('127.0.0.1', 0), Redirect) as server:
            host = f'http://127.0.0.1:{server.server_port}'
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                with patch.dict(os.environ, {'NO_PROXY': '127.0.0.1,localhost', 'no_proxy': '127.0.0.1,localhost'}):
                    self.assertEqual(providers.https_transport(host + '/begin', {'Authorization': 'Bearer fixture'})[1], 302)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(seen, [('/begin', True)])


class Codex(Harness):
    def test_valid_codex_oauth_credential_is_accepted(self):
        evidence = codex.CodexAdapter().authenticate(directory=self.agent)
        self.assertEqual(evidence['mechanism'], 'oauth')

    def test_missing_codex_credential_is_refused(self):
        self.write_credentials(commandcode={'type': 'oauth', 'access': TOKEN})
        with self.assertRaises(quota.QuotaRefusal) as raised:
            codex.CodexAdapter().authenticate(directory=self.agent)
        self.assertIn('no openai-codex credential', str(raised.exception))

    def test_non_oauth_codex_credential_is_refused(self):
        self.write_credentials(**{'openai-codex': {'type': 'api_key', 'access': TOKEN,
                                                   'refresh': 'r'}})
        with self.assertRaises(quota.QuotaRefusal) as raised:
            codex.CodexAdapter().authenticate(directory=self.agent)
        self.assertIn('not an oauth credential', str(raised.exception))

    def test_codex_credential_without_refresh_is_refused(self):
        self.write_credentials(**{'openai-codex': {'type': 'oauth', 'access': TOKEN}})
        with self.assertRaises(quota.QuotaRefusal) as raised:
            codex.CodexAdapter().authenticate(directory=self.agent)
        self.assertIn('no usable refresh field', str(raised.exception))

    def test_api_key_environment_is_not_forwarded_to_a_worker(self):
        home = self.root / 'home'
        metered = {'OPENAI_API_KEY': 'sk-not-forwarded', 'OPENAI_BASE_URL': 'https://evil',
                   'ANTHROPIC_API_KEY': 'a', 'ANTHROPIC_OAUTH_TOKEN': 'b',
                   'COMMAND_CODE_API_KEY': 'c', 'COMMANDCODE_API_KEY': 'd'}
        with patch.dict(os.environ, metered):
            env = worker.child_environment(self.agent, home)
        for key in metered:
            self.assertNotIn(key, env, key)
        self.assertNotIn('sk-not-forwarded', env.values())
        self.assertEqual(env['PI_CODING_AGENT_DIR'], str(self.agent))
        self.assertEqual(env['HOME'], str(home))

    def test_no_route_names_anthropic_and_codex_never_falls_back_to_openai(self):
        routes = {role: worker.route(role) for role in worker.ROLES}
        routes['reviewer:high'] = worker.route('reviewer', high_risk=True)
        self.assertEqual({provider for provider, _ in routes.values()},
                         {'commandcode', 'openai-codex'})
        self.assertNotIn('openai', routes['reviewer'])
        self.assertNotIn('anthropic', {provider for provider, _ in routes.values()})


def fixture_codex_entitlement():
    return patch.multiple(codex.CodexAdapter, entitlement_support='machine-verified',
                          entitlement=lambda *_a, **_kw: {'source': 'machine-verified',
                                                         'included_only': True})


class Lock(Harness):
    def setUp(self):
        super().setUp()
        entitlement = fixture_codex_entitlement()
        entitlement.start()
        self.addCleanup(entitlement.stop)

    def test_second_concurrent_launch_is_refused(self):
        guard = registry().guard(route('reviewer'), directory=self.agent)
        self.addCleanup(guard.release)
        with self.assertRaises(providers.Refusal) as raised:
            registry().guard(route('reviewer'), directory=self.agent)
        self.assertIn('holds the openai-codex lock', str(raised.exception))

    def test_guard_accepted_then_released_can_be_taken_again(self):
        guard = registry().guard(route('reviewer'), directory=self.agent)
        guard.release()
        second = registry().guard(route('reviewer'), directory=self.agent)
        second.release()

    def test_release_is_idempotent(self):
        guard = registry().guard(route('reviewer'), directory=self.agent)
        guard.release()
        guard.release()

    def test_lock_file_is_private_and_symlink_proof(self):
        guard = registry().guard(route('reviewer'), directory=self.agent)
        guard.release()
        path = self.agent / 'factory' / 'locks' / 'openai-codex.lock'
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((path.parent).stat().st_mode & 0o777, 0o700)
        path.unlink()
        path.symlink_to(self.root / 'elsewhere')
        with self.assertRaises(providers.Refusal):
            registry().guard(route('reviewer'), directory=self.agent)

    def test_a_refused_preflight_releases_the_lock(self):
        with patch.object(codex.CodexAdapter, 'authenticate',
                          side_effect=quota.QuotaRefusal('the credential is expired')):
            with self.assertRaises(quota.QuotaRefusal):
                registry().guard(route('reviewer'), directory=self.agent)
        guard = registry().guard(route('reviewer'), directory=self.agent)
        guard.release()

    def test_a_process_that_exits_while_holding_the_lock_does_not_wedge_it(self):
        holder = subprocess.Popen([sys.executable, '-c', (
            'import sys; sys.path.insert(0, sys.argv[1]);\n'
            'from pathlib import Path; import runpy;\n'
            'import shipwright_providers as p;\n'
            'runpy.run_path(sys.argv[3])["fixture_codex_entitlement"]().start();\n'
            'r = p.registry(); g = r.guard(r.route("reviewer"), directory=Path(sys.argv[2]));\n'
            'print("held", flush=True);\n'
            'import time; time.sleep(30)'
        ), str(Path(quota.__file__).parent), str(self.agent), str(Path(__file__).resolve())],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), 'held')
        with self.assertRaises(providers.Refusal):
            registry().guard(route('reviewer'), directory=self.agent)
        holder.kill()
        holder.wait(timeout=10)
        # The kernel drops the flock with the process, so recovery needs no cleanup step.
        for _ in range(100):
            try:
                guard = registry().guard(route('reviewer'), directory=self.agent)
            except providers.Refusal:
                time.sleep(0.05)
                continue
            guard.release()
            break
        else:
            self.fail('provider lock stayed held after the holder exited')


class Launch(Harness):
    """The guard runs inside run_worker, before any provider process exists.

    A real stub `pi` stands in for the provider: it drops a marker file when it
    starts, so "the process never ran" is observed, not mocked.
    """

    def setUp(self):
        super().setUp()
        repo = self.root / 'repo'
        repo.mkdir()
        self.git(repo, 'init', '-q', '-b', 'main')
        (repo / 'a.txt').write_text('base\n')
        self.git(repo, 'add', 'a.txt')
        self.git(repo, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'base')
        self.base = self.git(repo, 'rev-parse', 'HEAD').strip()
        package = self.agent / 'npm' / 'node_modules' / 'pi-commandcode-provider'
        package.mkdir(parents=True)
        (package / 'package.json').write_text(json.dumps({'pi': {'extensions': ['./index.ts']}}))
        (package / 'index.ts').write_text('// stub\n')
        self.marker = self.root / 'provider-started'
        stub = self.root / 'stub-pi'
        stub.write_text(f'#!/bin/sh\necho started > {self.marker}\nexit 0\n')
        stub.chmod(0o755)
        self.env = {'SHIPWRIGHT_PI_BIN': str(stub), 'PI_CODING_AGENT_DIR': str(self.agent),
                    'SHIPWRIGHT_RUNTIME': str(self.root / 'run')}
        self.saved = {k: os.environ.get(k) for k in self.env}
        for key, value in self.env.items():
            os.environ[key] = value
        self.addCleanup(self.restore)

    def restore(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def git(self, cwd, *args):
        return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True,
                              text=True).stdout

    def tree(self, ident='w1'):
        return worker.allocate(str(self.root / 'repo'), self.base, ident)

    def test_guard_runs_before_the_provider_process_starts(self):
        seen = []

        def guard(_self, spec, **kwargs):
            seen.append(self.marker.exists())
            return providers.Guard(None, spec, {})

        with patch.object(providers.Registry, 'guard', guard):
            worker.run_worker('scout', self.tree(), 'context', 30)
        self.assertEqual(seen, [False], 'the guard must run before the provider process exists')
        self.assertTrue(self.marker.exists(), 'the stub provider never started')

    def test_quota_refusal_prevents_the_provider_process(self):
        with patch.object(providers.Registry, 'guard',
                          side_effect=providers.Refusal('monthly subscription credits are exhausted')):
            with self.assertRaises(worker.WorkerRefusal) as raised:
                worker.run_worker('scout', self.tree(), 'context', 30)
        self.assertIn('monthly subscription credits are exhausted', str(raised.exception))
        self.assertFalse(self.marker.exists(), 'a refused dispatch still started the provider')

    def test_quota_refusal_does_not_leak_the_credential(self):
        import contextlib
        import io
        stream = io.StringIO()
        with contextlib.redirect_stderr(stream), \
                patch.object(providers.Registry, 'guard',
                             side_effect=providers.Refusal('no auto-top-up attestation')):
            with self.assertRaises(worker.WorkerRefusal):
                worker.run_worker('scout', self.tree(), 'context', 30)
        self.assertNotIn(TOKEN, stream.getvalue())
        self.assertFalse(self.marker.exists())

    def test_real_guard_refuses_the_unsupported_commandcode_source_before_launch(self):
        # The real guard, no stub: Command Code declares its allowance source
        # unsupported, so the route refuses before any request and before the
        # provider process exists.
        def no_network(*args, **kwargs):
            self.fail('a refused route must not reach the quota endpoints')

        with patch.object(quota, 'commandcode_snapshot', no_network):
            with self.assertRaises(worker.WorkerRefusal) as raised:
                worker.run_worker('scout', self.tree(), 'context', 30)
        self.assertIn('unsupported-interface', str(raised.exception))
        self.assertNotIn(TOKEN, str(raised.exception))
        self.assertFalse(self.marker.exists(), 'a refused dispatch still started the provider')
    def test_real_guard_refuses_codex_with_oauth_before_launch(self):
        for high_risk in (False, True):
            with self.subTest(high_risk=high_risk), \
                    patch.object(codex.CodexAdapter, 'entitlement', side_effect=AssertionError('unexpected query')):
                with self.assertRaisesRegex(worker.WorkerRefusal, "source 'unavailable'"):
                    worker.run_worker('reviewer', self.tree(f'review-{high_risk}'), 'context', 30,
                                      high_risk=high_risk, reviewer_id='review-fixture', author_worker_id='author',
                                      review_commit=self.base, evidence_id='ev-fixture')
            self.assertFalse(self.marker.exists(), 'OAuth alone must not start a provider process')


if __name__ == '__main__':
    unittest.main(verbosity=2)
