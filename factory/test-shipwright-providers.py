#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Provider conformance suite and routing-engine tests.


`ProviderConformance` is the reusable contract every adapter must pass. A new
provider subclasses it, supplies four hooks, and gets the whole matrix: declared
billing class, discovery, credential handling, account identity, unavailable
models, capability declarations, entitlement source, credential leakage, cost
honesty and no substitution.

`RoutingEngine` covers the provider-neutral core: config validation, route
resolution, the policy engine's refusal of anything not subscription-safe, the
audit decision, and the acceptance test that matters most - a third provider
registered only through configuration and a registered adapter, with no change to
any factory core file.

No provider is contacted and no credential is real.
"""
import os as _os  # fixture: the adapter reads its permitted account from config
_os.environ.setdefault('SHIPWRIGHT_PERMITTED_ACCOUNT', 'example-org')
import io
import json
import contextlib
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shipwright_provider_codex as codex  # noqa: E402
import shipwright_providers as providers  # noqa: E402
import shipwright_quota as commandcode  # noqa: E402
import shipwright_worker as worker  # noqa: E402

TOKEN = 'oat-conformance-secret-9d2a'
ACCOUNT = {'org': {'login': 'example-org', 'id': 'org-1'}, 'user': {'userName': 'example-org'}}
CREDITS = {'credits': {'monthlyCredits': 250, 'purchasedCredits': 0, 'freeCredits': 5},
           'windowLimits': {'fiveHour': {'used': 10, 'cap': 100}, 'weekly': {'used': 100, 'cap': 1000}}}
SUBSCRIPTION = {'data': {'planId': 'goat-monthly', 'status': 'active', 'currentPeriodEnd': 2}}
SUMMARY = {'totalCost': 1.25, 'totalCount': 10}
PATHS = {commandcode.WHOAMI: ACCOUNT, commandcode.CREDITS: CREDITS,
         commandcode.SUBSCRIPTIONS: SUBSCRIPTION, commandcode.SUMMARY: SUMMARY}


class FakeTransport:
    def __init__(self, **overrides):
        self.payloads = dict(PATHS)
        self.payloads.update(overrides)
        self.calls = []

    def __call__(self, url, headers, timeout=15.0):
        self.calls.append(url)
        payload = self.payloads[urllib.parse.urlsplit(url).path]
        if isinstance(payload, tuple):
            return (url, *payload)
        if isinstance(payload, bytes):
            return url, 200, payload
        return url, 200, json.dumps(payload).encode()


class ProviderConformance(unittest.TestCase):
    """Contract every adapter must satisfy. Subclasses supply the hooks."""

    billing = None
    models = ()
    entitlement_source = None
    cost_known = False

    def make_adapter(self):
        raise NotImplementedError

    def write_credentials(self, directory):
        raise NotImplementedError

    def setUp(self):
        if self.__class__ is ProviderConformance:
            self.skipTest('abstract conformance contract base')
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.directory = self.root / 'agent'
        self.directory.mkdir()
        self.write_credentials(self.directory)
        self.transport = FakeTransport()
        self.adapter = self.make_adapter()

    def refuses(self, pattern, call):
        with self.assertRaises(providers.Refusal) as raised:
            call()
        self.assertIn(pattern, str(raised.exception))
        self.assertNotIn(TOKEN, str(raised.exception))
        return raised.exception

    # 1. declared billing class
    def test_declares_a_known_billing_class(self):
        self.assertIn(self.adapter.billing, providers.Billing.ALL)
        self.assertEqual(self.adapter.billing, self.billing)
        self.assertIn(self.adapter.billing, providers.Billing.SUBSCRIPTION_SAFE)

    # 2. discovery and unavailable models
    def test_discovery_declares_models_and_capabilities(self):
        discovery = self.adapter.discovery()
        self.assertEqual(discovery['models'], list(self.models))
        self.assertTrue(discovery['models'])
        capabilities = discovery['capabilities']
        self.assertIn('supported', capabilities)
        self.assertIn('unsupported', capabilities)
        self.assertTrue(set(capabilities['supported']) | set(capabilities['unsupported']))

    def test_unavailable_model_is_refused_not_substituted(self):
        self.refuses('does not serve model', lambda: self.adapter.runtime('no-such-model'))

    # 3. authentication success, missing, wrong type, expired/revoked
    def test_authentication_succeeds_with_a_stored_oauth_credential(self):
        identity = self.adapter.authenticate(directory=self.directory)
        self.assertEqual(identity['mechanism'], 'oauth')
        self.assertIn('account', identity)

    def test_missing_credential_is_refused(self):
        (self.directory / 'auth.json').unlink()
        self.refuses('no Pi credential store', lambda: self.adapter.authenticate(directory=self.directory))

    def test_wrong_credential_type_is_refused(self):
        self.write_credentials(self.directory, type='api_key')
        self.refuses('not an oauth credential',
                     lambda: self.adapter.authenticate(directory=self.directory))

    def test_revoked_or_expired_credential_is_refused(self):
        self.write_credentials(self.directory, access='')
        self.refuses('no usable access field',
                     lambda: self.adapter.authenticate(directory=self.directory))

    # 4. no API-key environment fallback
    def test_api_key_environment_is_not_a_credential_source(self):
        self.write_credentials(self.directory, type='api_key')
        metered = {'ANTHROPIC_API_KEY': TOKEN, 'OPENAI_API_KEY': TOKEN,
                   'OPENAI_BASE_URL': 'https://evil.example',
                   'COMMAND_CODE_API_KEY': TOKEN, 'COMMANDCODE_API_KEY': TOKEN}
        with patch.dict('os.environ', metered):
            self.refuses('not an oauth credential',
                         lambda: self.adapter.authenticate(directory=self.directory))

    # 5. entitlement source honesty
    def test_entitlement_reports_what_it_can_verify(self):
        evidence = self.adapter.entitlement(directory=self.directory, transport=self.transport)
        self.assertEqual(evidence['source'], self.entitlement_source)
        if evidence['source'] != 'machine-verified':
            self.assertIn('reason', evidence)

    def test_entitlement_gated_route_follows_the_declared_source(self):
        # An entitlement-gated route is dispatched only by a machine-verified
        # source. Every other source - unsupported, attested, unavailable - is
        # refused. Omitting the entitlement check from a route cannot bypass it.
        registry = self.registry(preflight=['authenticate', 'entitlement'])
        route = registry.route('reviewer')
        verified = self.entitlement_source == 'machine-verified'
        try:
            decision = registry.preflight(route, directory=self.directory,
                                          transport=self.transport)
        except providers.Refusal as exc:
            self.assertFalse(verified, 'a machine-verified adapter was refused')
            self.assertIn(self.entitlement_source, str(exc))
            self.assertNotIn(TOKEN, str(exc))
            return
        self.assertTrue(verified, 'an unverified source passed an entitlement-gated route')
        self.assertEqual(decision['quota_source'], 'machine-verified')
        self.assertEqual(decision['entitlement']['status'], 'verified')
        self.assertIs(decision['entitlement']['included_only'], True)
        self.assertNotIn(TOKEN, json.dumps(decision))

    # 6. usage and cost honesty
    def test_cost_is_a_decimal_string_or_explicitly_unknown(self):
        usage = self.adapter.usage(directory=self.directory, transport=self.transport)
        self.assertIsInstance(usage['cost'], str)
        if not self.cost_known:
            self.assertEqual(usage['cost'], 'unknown')
        self.assertNotIn(TOKEN, json.dumps(usage))

    # 7. runtime names exactly the declared provider
    def test_runtime_names_only_the_declared_provider(self):
        runtime = self.adapter.runtime(self.models[0])
        self.assertEqual(runtime['provider'], self.adapter.name)
        self.assertNotIn(runtime['provider'], ('openai', 'anthropic'))

    # 8. no credential leakage on any path
    def test_no_credential_appears_in_errors_or_output(self):
        stream = io.StringIO()
        cases = [lambda: self.adapter.authenticate(directory=self.root / 'absent'),
                 lambda: self.adapter.runtime('no-such-model'),
                 lambda: self.adapter.entitlement(directory=self.directory,
                                                  transport=lambda *a, **k: (_ for _ in ()).throw(
                                                      OSError('boom')))]
        with contextlib.redirect_stderr(stream), contextlib.redirect_stdout(stream):
            for case in cases:
                try:
                    case()
                except Exception as exc:  # noqa: BLE001 - refusal type varies by adapter
                    self.assertNotIn(TOKEN, str(exc))
        self.assertNotIn(TOKEN, stream.getvalue())

    def test_credentials_are_not_copied_into_the_workspace(self):
        self.adapter.authenticate(directory=self.directory)
        self.assertFalse((Path(__file__).resolve().parent / 'auth.json').exists())

    def registry(self, preflight=('authenticate',)):
        config = {
            'version': 1,
            'providers': {self.adapter.name: {'adapter': 'conformance',
                                              'billing': self.adapter.billing,
                                              'status': 'enabled', 'extension': None}},
            'accounts': {'acct': {'provider': self.adapter.name, 'identity': None}},
            'routes': {'reviewer': {'normal': {'provider': self.adapter.name,
                                              'account': 'acct',
                                              'model': self.models[0],
                                              'capabilities': ['text'],
                                              'preflight': list(preflight)}}},
        }
        return providers.Registry(config, adapters_map={'conformance': lambda: self.adapter})


class CommandCodeConformance(ProviderConformance):
    billing = providers.Billing.INCLUDED_VERIFIED_WINDOW
    models = ('deepseek/deepseek-v4.1-flash',)
    entitlement_source = 'unsupported-interface'
    cost_known = True

    def make_adapter(self):
        return commandcode.CommandCodeAdapter()

    def write_credentials(self, directory, **overrides):
        entry = {'type': 'oauth', 'access': TOKEN, 'refresh': 'r', 'expires': 1}
        entry.update(overrides)
        (directory / 'auth.json').write_text(
            json.dumps({'commandcode': entry}), encoding='utf-8')

    def setUp(self):
        super().setUp()
        attestation = self.directory / 'factory' / 'billing-attestation.json'
        attestation.parent.mkdir(parents=True, exist_ok=True)
        attestation.write_text(json.dumps({
            'auto_topup_disabled': True, 'account': 'example-org',
            'operator': 'op@example.invalid', 'attested_at': '2026-12-11T00:00:00Z'}),
            encoding='utf-8')


class CodexConformance(ProviderConformance):
    billing = providers.Billing.INCLUDED_SUBSCRIPTION
    models = ('gpt-6.2-sol',)
    entitlement_source = 'unavailable'
    cost_known = False

    def make_adapter(self):
        return codex.CodexAdapter()

    def write_credentials(self, directory, **overrides):
        entry = {'type': 'oauth', 'access': TOKEN, 'refresh': 'r', 'expires': 1,
                 'accountId': 'acct-1'}
        entry.update(overrides)
        (directory / 'auth.json').write_text(
            json.dumps({'openai-codex': entry}), encoding='utf-8')


class MockProviderAdapter:
    """A third provider that exists only for this test: no core file knows it."""

    name = 'mock-sub'
    billing = providers.Billing.INCLUDED_SUBSCRIPTION

    def discovery(self):
        return {'models': ['mock-1'], 'capabilities': {'supported': ['text'],
                                                       'unsupported': ['tool-execution']}}

    def authenticate(self, *, directory=None):
        providers.oauth_credential(self.name, directory=directory or providers.agent_directory())
        return {'account': 'mock-account', 'mechanism': 'oauth'}

    def entitlement(self, *, directory=None, transport=None, now=None):
        return {'source': 'machine-verified', 'account': 'mock-account', 'cost': '0',
                'included_only': True}

    def usage(self, *, directory=None, transport=None, now=None):
        return {'cost': '0', 'detail': {}}

    def runtime(self, model):
        if model != 'mock-1':
            providers.refuse(f'mock-sub adapter does not serve model {model!r}')
        return {'provider': 'mock-sub', 'extension': None}


class MockConformance(ProviderConformance):
    billing = providers.Billing.INCLUDED_SUBSCRIPTION
    models = ('mock-1',)
    entitlement_source = 'machine-verified'
    cost_known = True

    def make_adapter(self):
        return MockProviderAdapter()

    def write_credentials(self, directory, **overrides):
        entry = {'type': 'oauth', 'access': TOKEN, 'refresh': 'r'}
        entry.update(overrides)
        (directory / 'auth.json').write_text(json.dumps({'mock-sub': entry}), encoding='utf-8')


BASE_CONFIG = {
    'version': 1,
    'providers': {'cmd': {'adapter': 'commandcode', 'billing': 'included-with-verified-window'},
                  'cdx': {'adapter': 'openai-codex', 'billing': 'included-subscription'}},
    'accounts': {'a': {'provider': 'cmd', 'identity': 'example-org'},
                 'b': {'provider': 'cdx', 'identity': None}},
    'routes': {
        'scout': {'normal': {'provider': 'cmd', 'account': 'a', 'model': 'deepseek/deepseek-v4.1-flash'}},
        'reviewer': {'normal': {'provider': 'cdx', 'account': 'b', 'model': 'gpt-6.2-sol',
                                'preflight': ['authenticate']},
                     'high_risk': {'provider': 'cdx', 'account': 'b', 'model': 'gpt-6.2-sol',
                                   'preflight': ['authenticate']}},
    },
}


def config(**changes):
    import copy
    base = copy.deepcopy(BASE_CONFIG)
    base.update(changes)
    return base


class RoutingEngine(unittest.TestCase):
    def test_registry_resolves_every_current_route(self):
        registry = providers.registry()
        for role in ('scout', 'planner', 'ship', 'reviewer'):
            route = registry.route(role)
            self.assertEqual(route.status, 'enabled')
            self.assertIn(route.billing, providers.Billing.SUBSCRIPTION_SAFE)
            self.assertNotEqual(route.provider, 'anthropic')
            self.assertNotIn('astra', route.model)

    def test_unknown_role_and_high_risk_absence_refuse(self):
        registry = providers.registry()
        for role in ('worker', '', 'Reviewer'):
            with self.assertRaises(providers.Refusal):
                registry.route(role)
        with self.assertRaises(providers.Refusal):
            registry.route('scout', high_risk=True)

    def test_worker_route_is_the_registry_route(self):
        registry = providers.registry()
        for role in worker.ROLES:
            self.assertEqual(worker.route(role),
                             (registry.route(role).provider, registry.route(role).model))

    def test_metered_and_prepaid_billing_are_refused_for_dispatch(self):
        for billing in ('metered-api', 'prepaid-credits', 'unknown', 'operator-attested'):
            with self.subTest(billing=billing):
                adapter = MockProviderAdapter()
                adapter.billing = billing
                cfg = {'version': 1,
                       'providers': {'mock-sub': {'adapter': 'mock', 'billing': billing}},
                       'accounts': {'acct': {'provider': 'mock-sub', 'identity': 'mock-account'}},
                       'routes': {'scout': {'normal': {'provider': 'mock-sub', 'account': 'acct',
                                                       'model': 'mock-1',
                                                       'preflight': ['authenticate']}}}}
                registry = providers.Registry(cfg, adapters_map={'mock': lambda: adapter})
                route = registry.route('scout')
                with self.assertRaises(providers.Refusal) as raised:
                    registry.preflight(route, directory=self.credential_dir())
                self.assertIn('subscription-only', str(raised.exception))

    def test_route_billing_must_match_adapter_billing(self):
        cfg = config(providers={'cmd': {'adapter': 'commandcode', 'billing': 'free-tier'},
                                'cdx': {'adapter': 'openai-codex', 'billing': 'included-subscription'}})
        registry = providers.Registry(cfg)
        with self.assertRaises(providers.Refusal) as raised:
            registry.preflight(registry.route('scout'), directory=Path('/tmp'))
        self.assertIn('but adapter', str(raised.exception))

    def test_disabled_and_awaiting_verification_routes_refuse(self):
        for status in ('disabled', 'awaiting-verification', 'unavailable'):
            with self.subTest(status=status):
                cfg = config()
                cfg['routes']['scout']['normal']['status'] = status
                registry = providers.Registry(cfg)
                with self.assertRaises(providers.Refusal) as raised:
                    registry.route('scout')
                self.assertIn(status, str(raised.exception))

    def test_model_not_reported_by_the_adapter_is_refused(self):
        cfg = config()
        cfg['routes']['scout']['normal']['model'] = 'gpt-6.2-astra'
        registry = providers.Registry(cfg)
        with self.assertRaises(providers.Refusal) as raised:
            registry.preflight(registry.route('scout'), directory=Path('/tmp'))
        self.assertIn('does not report as available', str(raised.exception))

    def test_unsupported_capability_is_refused(self):
        cfg = config()
        cfg['routes']['scout']['normal']['capabilities'] = ['tool-execution']
        registry = providers.Registry(cfg)
        with self.assertRaises(providers.Refusal) as raised:
            registry.preflight(registry.route('scout'), directory=Path('/tmp'))
        self.assertIn('unsupported capability', str(raised.exception))

    def test_unknown_adapter_provider_account_and_preflight_refuse(self):
        cases = {
            'unknown adapter': config(providers={'cmd': {'adapter': 'nope', 'billing': 'included-subscription'}}),
            'unknown keys': config(),
        }
        cases['unknown keys']['routes']['scout']['normal']['vendor_hack'] = True
        cases['unknown account'] = config()
        cases['unknown account']['routes']['scout']['normal']['account'] = 'nobody'
        cases['unknown provider'] = config()
        cases['unknown provider']['routes']['scout']['normal']['provider'] = 'nobody'
        cases['unknown preflight'] = config()
        cases['unknown preflight']['routes']['scout']['normal']['preflight'] = ['reverse-engineer']
        cases['bad version'] = config(version=2)
        for label, cfg in cases.items():
            with self.subTest(case=label):
                with self.assertRaises(providers.Refusal):
                    providers.Registry(cfg).route('scout')

    def test_account_must_belong_to_its_provider(self):
        cfg = config()
        cfg['routes']['scout']['normal']['account'] = 'b'
        with self.assertRaises(providers.Refusal) as raised:
            providers.Registry(cfg)
        self.assertIn('belongs to another provider', str(raised.exception))

    def credential_dir(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        directory = Path(scratch.name)
        (directory / 'auth.json').write_text(json.dumps(
            {'mock-sub': {'type': 'oauth', 'access': TOKEN, 'refresh': 'r'}}))
        return directory

    def test_identity_mismatch_is_refused(self):
        adapter = MockProviderAdapter()
        directory = self.credential_dir()
        cfg = {'version': 1,
               'providers': {'mock-sub': {'adapter': 'mock', 'billing': 'included-subscription'}},
               'accounts': {'acct': {'provider': 'mock-sub', 'identity': 'someone-else'}},
               'routes': {'reviewer': {'normal': {'provider': 'mock-sub', 'account': 'acct',
                                                 'model': 'mock-1', 'preflight': ['authenticate']}}}}
        registry = providers.Registry(cfg, adapters_map={'mock': lambda: adapter})
        with self.assertRaises(providers.Refusal) as raised:
            registry.preflight(registry.route('reviewer'), directory=directory)
        self.assertIn('is not the configured identity', str(raised.exception))

    def test_audit_decision_is_complete_and_free_of_raw_bodies(self):
        adapter = MockProviderAdapter()
        cfg = {'version': 1,
               'providers': {'mock-sub': {'adapter': 'mock', 'billing': 'included-subscription'}},
               'accounts': {'a': {'provider': 'mock-sub', 'identity': 'mock-account'}},
               'routes': {'scout': {'normal': {'provider': 'mock-sub', 'account': 'a',
                                              'model': 'mock-1',
                                              'capabilities': ['text'],
                                              'preflight': ['authenticate', 'entitlement']}}}}
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        directory = Path(scratch.name) / 'agent'
        directory.mkdir()
        (directory / 'auth.json').write_text(json.dumps(
            {'mock-sub': {'type': 'oauth', 'access': TOKEN, 'refresh': 'r'}}))
        registry = providers.Registry(cfg, adapters_map={'mock': lambda: adapter})
        decision = registry.preflight(registry.route('scout'), directory=directory,
                                      transport=FakeTransport())
        self.assertEqual(decision['provider'], 'mock-sub')
        self.assertEqual(decision['account'], 'a')
        self.assertEqual(decision['model'], 'mock-1')
        self.assertEqual(decision['quota_source'], 'machine-verified')
        self.assertEqual(decision['capabilities_satisfied'], ['text'])
        self.assertEqual([check['check'] for check in decision['checks']],
                         ['authenticate', 'entitlement'])
        self.assertFalse(decision['dispatch_attempted'])
        self.assertIsNone(decision['rejected'])
        self.assertEqual(decision['account_observed'], 'mock-account')
        serialized = json.dumps(decision)
        self.assertNotIn(TOKEN, serialized)
        self.assertNotIn('monthlyCredits', serialized)

    def test_rejected_route_records_the_reason(self):
        registry = providers.registry()
        with self.assertRaises(providers.Refusal) as raised:
            registry.route('scout', high_risk=True)
        self.assertIn('no high-risk route', str(raised.exception))


class AccountIsolation(unittest.TestCase):
    """Two accounts of one provider stay separate, and nothing is cached."""

    def registry(self, adapter):
        cfg = {'version': 1,
               'providers': {'mock-sub': {'adapter': 'mock', 'billing': 'included-subscription'}},
               'accounts': {'one': {'provider': 'mock-sub', 'identity': 'mock-account'},
                            'two': {'provider': 'mock-sub', 'identity': 'other-account'}},
               'routes': {'scout': {'normal': {'provider': 'mock-sub', 'account': 'one',
                                               'model': 'mock-1',
                                               'preflight': ['authenticate', 'entitlement']}},
                          'planner': {'normal': {'provider': 'mock-sub', 'account': 'two',
                                                 'model': 'mock-1',
                                                 'preflight': ['authenticate']}}}}
        return providers.Registry(cfg, adapters_map={'mock': lambda: adapter})

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name) / 'agent'
        self.directory.mkdir()
        (self.directory / 'auth.json').write_text(json.dumps(
            {'mock-sub': {'type': 'oauth', 'access': TOKEN, 'refresh': 'r'}}))

    def test_two_accounts_of_one_provider_stay_separate(self):
        registry = self.registry(MockProviderAdapter())
        decision = registry.preflight(registry.route('scout'), directory=self.directory)
        self.assertEqual(decision['account'], 'one')
        self.assertEqual(decision['account_observed'], 'mock-account')
        with self.assertRaises(providers.Refusal) as raised:
            registry.preflight(registry.route('planner'), directory=self.directory)
        self.assertIn('is not the configured identity', str(raised.exception))
        self.assertNotIn(TOKEN, str(raised.exception))

    def test_no_entitlement_decision_is_cached_between_dispatches(self):
        class Shifting(MockProviderAdapter):
            source = 'machine-verified'

            def entitlement(self, *, directory=None, transport=None, now=None):
                return {**super().entitlement(directory=directory), 'source': self.source}

        adapter = Shifting()
        registry = self.registry(adapter)
        first = registry.preflight(registry.route('scout'), directory=self.directory)
        self.assertEqual(first['entitlement']['status'], 'verified')
        adapter.source = 'unavailable'
        with self.assertRaises(providers.Refusal) as raised:
            registry.preflight(registry.route('scout'), directory=self.directory)
        self.assertIn("'unavailable'", str(raised.exception))


class EntitlementRecord(unittest.TestCase):
    """The audit decision carries a normalized, provenance-aware entitlement record."""

    def decide(self, adapter_key, adapter, provider_cfg, account, model, preflight, credentials,
               attestation=None, transport=None):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        directory = Path(scratch.name) / 'agent'
        directory.mkdir()
        (directory / 'auth.json').write_text(json.dumps(credentials))
        if attestation:
            target = directory / 'factory' / 'billing-attestation.json'
            target.parent.mkdir(parents=True)
            target.write_text(json.dumps(attestation))
        cfg = {'version': 1, 'providers': {'p': {'adapter': adapter_key, **provider_cfg}},
               'accounts': {'a': {'provider': 'p', 'identity': account}},
               'routes': {'reviewer': {'normal': {'provider': 'p', 'account': 'a', 'model': model,
                                                  'preflight': preflight}}}}
        registry = providers.Registry(cfg, adapters_map={adapter_key: lambda: adapter})
        return registry.preflight(registry.route('reviewer'), directory=directory,
                                  transport=transport)

    def command_code_evidence(self):
        adapter = commandcode.CommandCodeAdapter()
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        directory = Path(scratch.name)
        (directory / 'auth.json').write_text(json.dumps(
            {'commandcode': {'type': 'oauth', 'access': TOKEN, 'refresh': 'r'}}))
        attestation = directory / 'factory' / 'billing-attestation.json'
        attestation.parent.mkdir()
        attestation.write_text(json.dumps(
            {'auto_topup_disabled': True, 'account': 'example-org', 'operator': 'op',
             'attested_at': 'now'}))
        return adapter.entitlement(directory=directory, transport=FakeTransport())

    def test_the_real_command_code_record_is_unverified_because_the_source_is_unsupported(self):
        route = type('R', (), {'provider': 'commandcode', 'adapter': 'commandcode'})()
        record = providers.normalize_entitlement(self.command_code_evidence(), route)
        self.assertEqual((record['status'], record['source']),
                         ('unverified', 'unsupported-interface'))
        self.assertEqual(record['plan'], 'goat-monthly')
        self.assertIs(record['supported_interface'], False)
        self.assertEqual(record['validity'], 'this-dispatch-only')
        self.assertIn('reason', record)
        self.assertTrue(record['operator_attestation']['auto_topup_disabled'])
        self.assertNotIn('path', record['operator_attestation'])
        self.assertNotIn(TOKEN, json.dumps(record))

    def test_a_real_command_code_route_refuses_dispatch_on_that_source(self):
        with self.assertRaises(providers.Refusal) as raised:
            self.decide(
                'cc', commandcode.CommandCodeAdapter(),
                {'billing': 'included-with-verified-window'}, 'example-org',
                'deepseek/deepseek-v4.1-flash', ['authenticate', 'entitlement'],
                {'commandcode': {'type': 'oauth', 'access': TOKEN, 'refresh': 'r'}},
                attestation={'auto_topup_disabled': True, 'account': 'example-org',
                             'operator': 'op', 'attested_at': 'now'},
                transport=FakeTransport())
        self.assertIn('unsupported-interface', str(raised.exception))
        self.assertNotIn(TOKEN, str(raised.exception))

    def test_machine_verified_record_marks_the_attestation_separately(self):
        decision = self.decide(
            'mock', MockProviderAdapter(), {'billing': 'included-subscription'},
            None, 'mock-1', ['authenticate', 'entitlement'],
            {'mock-sub': {'type': 'oauth', 'access': TOKEN, 'refresh': 'r'}})
        record = decision['entitlement']
        self.assertEqual((record['status'], record['source']), ('verified', 'machine-verified'))
        self.assertEqual((record['provider'], record['adapter']), ('p', 'mock'))
        self.assertEqual(record['validity'], 'this-dispatch-only')
        self.assertNotIn(TOKEN, json.dumps(decision))

    def test_codex_refuses_even_when_route_omits_entitlement(self):
        for checks in ([], ['authenticate'], ['usage']):
            with self.subTest(checks=checks), self.assertRaisesRegex(providers.Refusal, "source 'unavailable'"):
                self.decide('cx', codex.CodexAdapter(), {'billing': 'included-subscription'},
                            None, 'gpt-6.2-sol', checks,
                            {'openai-codex': {'type': 'oauth', 'access': TOKEN, 'refresh': 'r'}})

    def test_machine_verified_snapshot_alone_is_not_billing_proof(self):
        adapter = MockProviderAdapter()
        for eligibility in (None, False, 1, 'true'):
            evidence = {**adapter.entitlement(), 'included_only': eligibility}
            with self.subTest(eligibility=eligibility), patch.object(adapter, 'entitlement', return_value=evidence):
                with self.assertRaisesRegex(providers.Refusal, 'cannot establish included-only billing'):
                    self.decide('mock', adapter, {'billing': 'included-subscription'}, None,
                                'mock-1', [], {'mock-sub': {'type': 'oauth', 'access': TOKEN}})

    def test_unavailable_entitlement_source_is_never_verified(self):
        with self.assertRaises(providers.Refusal) as raised:
            self.decide('cx', codex.CodexAdapter(), {'billing': 'included-subscription'}, None,
                        'gpt-6.2-sol', ['authenticate', 'entitlement'],
                        {'openai-codex': {'type': 'oauth', 'access': TOKEN, 'refresh': 'r'}})
        self.assertIn("reports entitlement source 'unavailable'", str(raised.exception))

    def test_operator_attestation_cannot_raise_an_unverified_source(self):
        evidence = {'source': 'operator-attested', 'account': 'x',
                    'attestation': {'auto_topup_disabled': True}}
        route = type('R', (), {'provider': 'p', 'adapter': 'a'})()
        record = providers.normalize_entitlement(evidence, route)
        self.assertEqual(record['status'], 'unverified')
        self.assertIn('operator_attestation', record)

    def test_unknown_evidence_fields_are_not_copied(self):
        route = type('R', (), {'provider': 'p', 'adapter': 'a'})()
        record = providers.normalize_entitlement(
            {'source': 'machine-verified', 'token': TOKEN, 'raw_body': {'x': 1}}, route)
        self.assertNotIn('token', record)
        self.assertNotIn('raw_body', record)


class CoreHasNoVendorKnowledge(unittest.TestCase):
    """Adding a provider must never require editing a core module."""

    # The CLI is a core entry point too: a vendor shortcut there would bypass the
    # registry just as effectively as one in the worker.
    CORE = ('shipwright_worker.py', 'shipwright_flow.py', 'shipwright_security.py',
            'shipwright_evidence.py', 'shipwright_telemetry.py', 'shipwright')
    VENDOR = ('commandcode', 'openai-codex', 'openai_api_key', 'anthropic_api_key',
              'api.commandcode.ai', 'api.openai.com', 'deepseek', 'gpt-6', 'exampleorg')

    def test_core_modules_name_no_vendor_endpoint_model_or_credential_variable(self):
        here = Path(__file__).resolve().parent
        for name in self.CORE:
            text = (here / name).read_text(encoding='utf-8').lower()
            for needle in self.VENDOR:
                for number, line in enumerate(text.splitlines(), 1):
                    stripped = line.strip()
                    if needle in line and not stripped.startswith('#'):
                        self.fail(f'{name}:{number} mentions vendor {needle!r}: {stripped[:80]}')


class ThirdProvider(unittest.TestCase):
    """A mock provider registered only through config plus an adapter."""

    def setUp(self):
        providers.register_adapter('mock', lambda: MockProviderAdapter(), replace=True)
        self.addCleanup(lambda: providers._ADAPTERS.pop('mock', None))
        self.cfg = {'version': 1,
                    'providers': {'mock-sub': {'adapter': 'mock',
                                               'billing': 'included-subscription',
                                               'status': 'enabled'}},
                    'accounts': {'mock': {'provider': 'mock-sub', 'identity': 'mock-account'}},
                    'routes': {'reviewer': {'normal': {'provider': 'mock-sub', 'account': 'mock',
                                                      'model': 'mock-1',
                                                      'capabilities': ['text'],
                                                      'preflight': ['authenticate']}}}}
        self.registry = providers.Registry(self.cfg)

    def credential_dir(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        directory = Path(scratch.name)
        (directory / 'auth.json').write_text(json.dumps(
            {'mock-sub': {'type': 'oauth', 'access': TOKEN, 'refresh': 'r'}}))
        return directory

    def test_a_third_provider_is_routable_without_core_changes(self):
        route = self.registry.route('reviewer')
        self.assertEqual((route.provider, route.model), ('mock-sub', 'mock-1'))
        decision = self.registry.preflight(route, directory=self.credential_dir())
        self.assertEqual(decision['provider'], 'mock-sub')
        self.assertEqual(decision['quota_source'], 'machine-verified')
        self.assertEqual(self.registry.runtime(route)['provider'], 'mock-sub')

    def test_a_third_provider_can_be_guarded_with_a_lock(self):
        directory = self.credential_dir()
        self.registry.route('reviewer')
        self.registry._routes[('reviewer', False)].preflight = ('authenticate',)
        guard = self.registry.guard(self.registry.route('reviewer'), directory=directory)
        self.addCleanup(guard.release)
        self.assertIn('mock-sub', str(guard.decision['provider']))
        with self.assertRaises(providers.Refusal):
            self.registry.guard(self.registry.route('reviewer'), directory=directory)

    def test_unregistered_provider_stays_unavailable(self):
        cfg = dict(self.cfg)
        cfg['providers'] = {**cfg['providers'],
                            'ghost': {'adapter': 'ghost', 'billing': 'included-subscription'}}
        with self.assertRaises(providers.Refusal) as raised:
            providers.Registry(cfg)
        self.assertIn('unknown adapter', str(raised.exception))

    def test_shipped_config_never_enables_astra_or_anthropic(self):
        registry = providers.registry()
        for role in ('scout', 'planner', 'ship', 'reviewer'):
            for high_risk in (False, True):
                try:
                    route = registry.route(role, high_risk=high_risk)
                except providers.Refusal:
                    continue
                self.assertNotEqual(route.provider, 'anthropic')
                self.assertNotIn('astra', route.model)


class ExampleConfigs(unittest.TestCase):
    """The example configuration shipped to users must actually load."""

    def test_example_routes_load_and_every_route_is_disabled(self):
        root = Path(__file__).resolve().parent.parent
        config = json.loads((root / 'config/routes.example.json').read_text())
        registry = providers.Registry(config, source='config/routes.example.json')
        self.assertTrue(registry.providers)
        for route in registry.routes():
            self.assertEqual(route.status, 'disabled',
                             f'{route.role} (high_risk={route.high_risk}) must ship disabled')
        self.assertTrue(registry.accounts)

    def test_example_profile_shape_matches_the_generator(self):
        root = Path(__file__).resolve().parent.parent
        example = json.loads((root / 'config/profile.example.json').read_text())
        self.assertIn('provenance', example)
        self.assertEqual(set(example['provenance']),
                         {'languages', 'build', 'test', 'ci', 'toolchain', 'security', 'operational'})
        self.assertIn('<40-hex commit SHA of HEAD when observed>', example['observed_at'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
