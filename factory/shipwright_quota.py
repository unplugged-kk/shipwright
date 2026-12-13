#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Command Code provider adapter for the factory routing core.

Implements the adapter contract in `shipwright_providers.py` for the
`commandcode` Pi provider. Everything vendor-specific about Command Code lives
here: the credential shape, the alpha quota endpoints, the strict parsing rules
and the operator auto-top-up attestation.

Command Code quota is read from the alpha endpoints the installed
`pi-commandcode-provider` 0.8.8 uses (`/alpha/whoami`, `/alpha/billing/credits`,
`/alpha/billing/subscriptions`, optional `/alpha/usage/summary`) against
`https://api.commandcode.ai` with a bearer credential. That is an alpha contract
with no stability promise: every field is required explicitly and any shape
change is a refusal, never a zero. The upstream parser defaults absent credit
fields to 0; this adapter deliberately does not, because turning "unknown" into
"0 remaining" would silently authorise or silently block.

The credential comes only from `auth.json` in the Pi agent directory, must be an
`oauth` entry, and is never logged, echoed or copied. Environment API-key
variables are not consulted, so a metered key in the operator's shell cannot
become the thing that pays for a worker.

Two things this adapter cannot know, stated rather than implied: whether
automatic credit top-up is disabled (an operator attestation, not billing
evidence), and what a call will cost (reported spend is a past figure).

The snapshot source is `unsupported-interface`, never `machine-verified`: the
plugin's own documentation calls these endpoints internal and undocumented, so
the policy engine refuses a verified-window route on them. The adapter and its
parsing tests stay in place for the day a supported interface can supply the
same facts.
"""
from __future__ import annotations

import json
import math
import os
import time
import urllib.parse
from decimal import Decimal, InvalidOperation
from pathlib import Path

import shipwright_providers as core
from shipwright_providers import Billing

PROVIDER = 'commandcode'
API_BASE = 'https://api.commandcode.ai'
WHOAMI = '/alpha/whoami'
CREDITS = '/alpha/billing/credits'
SUBSCRIPTIONS = '/alpha/billing/subscriptions'
SUMMARY = '/alpha/usage/summary'
TIMEOUT_S = core.TIMEOUT_S
MAX_BYTES = core.MAX_BYTES
# The only account this adapter will accept. Operator-supplied, never hard-coded:
# which account may be billed is the operator's decision, and a published project
# must not ship someone's account identifier.
PERMITTED_ACCOUNT = os.environ.get('SHIPWRIGHT_PERMITTED_ACCOUNT', '')
PLAN_MARKER = 'goat'
ACTIVE_STATUS = 'active'
WINDOWS = ('fiveHour', 'weekly')
ATTESTATION_ENV = 'SHIPWRIGHT_BILLING_ATTESTATION'
ATTESTATION_NAME = 'billing-attestation.json'
MODELS = ('deepseek/deepseek-v4.1-flash',)
CAPABILITIES = {'supported': ['text', 'structured-output', 'long-context'],
                'unsupported': ['tool-execution', 'image-input']}

# Compatibility aliases: the refusal type and helper are the core's.
QuotaRefusal = core.Refusal
_refuse = core.refuse
agent_directory = core.agent_directory
https_transport = core.https_transport
credential_store = core.credential_store
oauth_credential = core.oauth_credential


# --- strict parsing ---------------------------------------------------------

def _record(value: object, field: str) -> dict:
    if not isinstance(value, dict):
        _refuse(f'{field} is missing or is not an object')
    return value


def _present(mapping: dict, key: str, field: str) -> object:
    if key not in mapping:
        _refuse(f'{field} is missing')
    return mapping[key]


def _credit(value: object, field: str) -> Decimal:
    """Exact non-negative credit amount. Missing, null, bool, NaN and negatives refuse."""
    if isinstance(value, bool) or value is None:
        _refuse(f'{field} is not a credit amount')
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            _refuse(f'{field} is not finite')
        amount = Decimal(str(value))
    elif isinstance(value, str) and value.strip():
        try:
            amount = Decimal(value.strip())
        except InvalidOperation:
            _refuse(f'{field} is not a decimal number')
    else:
        _refuse(f'{field} is not a credit amount')
    if not amount.is_finite() or amount < 0:
        _refuse(f'{field} is not a non-negative finite amount')
    return amount


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _refuse(f'{field} is missing or empty')
    return value.strip()


def _window(windows: dict, name: str) -> dict:
    field = f'windowLimits.{name}'
    entry = _record(_present(windows, name, field), field)
    used = _credit(_present(entry, 'used', f'{field}.used'), f'{field}.used')
    cap = _credit(_present(entry, 'cap', f'{field}.cap'), f'{field}.cap')
    if cap <= 0:
        _refuse(f'{field}.cap is not a positive limit')
    if used >= cap:
        _refuse(f'{name} limit is exhausted ({used} of {cap} used)')
    reset = entry.get('resetAt')
    return {'used': str(used), 'cap': str(cap), 'reset_at': reset if isinstance(reset, (str, int)) else None}


def parse_account(payload: object) -> dict:
    whoami = _record(payload, 'whoami response')
    org = whoami.get('org') if isinstance(whoami.get('org'), dict) else {}
    user = whoami.get('user') if isinstance(whoami.get('user'), dict) else {}
    login = org.get('login') or user.get('userName') or user.get('name')
    account = _text(login, 'account identity')
    if not PERMITTED_ACCOUNT:
        _refuse('no permitted Command Code account is configured (SHIPWRIGHT_PERMITTED_ACCOUNT)')
    if account != PERMITTED_ACCOUNT:
        _refuse(f'Command Code account {account!r} is not the permitted account')
    org_id = org.get('id')
    return {'login': account, 'org_id': org_id if isinstance(org_id, str) and org_id else None}


def parse_credits(payload: object) -> dict:
    body = _record(payload, 'credits response')
    credits = _record(_present(body, 'credits', 'credits'), 'credits')
    monthly = _credit(_present(credits, 'monthlyCredits', 'credits.monthlyCredits'),
                      'credits.monthlyCredits')
    purchased = _credit(_present(credits, 'purchasedCredits', 'credits.purchasedCredits'),
                        'credits.purchasedCredits')
    free = _credit(_present(credits, 'freeCredits', 'credits.freeCredits'), 'credits.freeCredits')
    windows = _record(_present(body, 'windowLimits', 'windowLimits'), 'windowLimits')
    limits = {name: _window(windows, name) for name in WINDOWS}
    if monthly <= 0:
        _refuse('monthly subscription credits are exhausted')
    if purchased != 0:
        # A non-zero purchased balance means spendable paid credit exists; the
        # operator policy is included capacity only.
        _refuse(f'purchased credits are not zero ({purchased})')
    return {'monthly': monthly, 'purchased': purchased, 'free': free, 'windows': limits}


def parse_subscription(payload: object) -> dict:
    body = _record(payload, 'subscription response')
    data = _record(_present(body, 'data', 'subscription data'), 'subscription data')
    plan = _text(_present(data, 'planId', 'planId'), 'planId')
    status = _text(_present(data, 'status', 'subscription status'), 'subscription status')
    if PLAN_MARKER not in plan.lower():
        _refuse(f'subscription plan {plan!r} is not an active GOAT plan')
    if status.lower() != ACTIVE_STATUS:
        _refuse(f'subscription status {status!r} is not active')
    period_end = data.get('currentPeriodEnd')
    return {'plan': plan, 'status': status,
            'period_end': period_end if isinstance(period_end, (str, int)) else None}


def parse_summary(payload: object) -> dict:
    body = _record(payload, 'usage summary response')
    cost = _credit(_present(body, 'totalCost', 'usage totalCost'), 'usage totalCost')
    count = _credit(_present(body, 'totalCount', 'usage totalCount'), 'usage totalCount')
    total = body.get('totalTokens', body.get('tokens'))
    tokens = _credit(total, 'usage totalTokens') if total is not None else None
    return {'total_cost': str(cost), 'total_count': str(count),
            'total_tokens': str(tokens) if tokens is not None else None}


# --- request ----------------------------------------------------------------

def _get(path: str, token: str, transport, timeout: float, params: dict | None = None) -> object:
    query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v})
    url = f'{API_BASE}{path}{"?" + query if query else ""}'
    headers = {'accept': 'application/json', 'Authorization': f'Bearer {token}'}
    final_url, status, body = transport(url, headers, timeout)
    parsed = urllib.parse.urlsplit(final_url)
    if f'{parsed.scheme}://{parsed.netloc}' != API_BASE:
        # A redirect would carry the bearer credential to another hostname.
        _refuse(f'{path} was redirected off {API_BASE}')
    if status in (401, 403):
        _refuse(f'Command Code rejected the credential ({status}) on {path}')
    if status != 200:
        _refuse(f'Command Code {path} returned HTTP {status}')
    if len(body) > MAX_BYTES:
        _refuse(f'Command Code {path} response exceeded {MAX_BYTES} bytes')
    try:
        return json.loads(body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        _refuse(f'Command Code {path} returned malformed JSON')


# --- snapshots --------------------------------------------------------------

def commandcode_snapshot(*, directory: Path | None = None, transport=None,
                         timeout: float = TIMEOUT_S, now=None) -> dict:
    """Fetch and validate one fresh Command Code quota snapshot.

    Every call hits the provider: a cached snapshot is never authorisation.
    """
    directory = directory or agent_directory()
    token = oauth_credential('commandcode', directory=directory).get('access')
    send = transport or https_transport
    account = parse_account(_get(WHOAMI, token, send, timeout))
    params = {'orgId': account['org_id']}
    credits = parse_credits(_get(CREDITS, token, send, timeout, params))
    subscription = parse_subscription(_get(SUBSCRIPTIONS, token, send, timeout, params))
    try:
        summary = parse_summary(_get(SUMMARY, token, send, timeout,
                                     {**params, 'since': subscription['period_end']}))
    except QuotaRefusal:
        # The summary endpoint is advisory (it reports spend, not allowance), so
        # an unavailable summary is recorded as unknown rather than treated as
        # zero cost and rather than blocking an otherwise valid snapshot.
        summary = None
    return {
        'account': account['login'],
        'plan': subscription['plan'],
        'plan_status': subscription['status'],
        'monthly_credits': str(credits['monthly']),
        'purchased_credits': str(credits['purchased']),
        'free_credits': str(credits['free']),
        'windows': credits['windows'],
        'usage': summary,
        'cost': 'unknown' if summary is None else summary['total_cost'],
        'observed_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now)),
    }


def attestation_path(directory: Path) -> Path:
    override = os.environ.get(ATTESTATION_ENV)
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            _refuse(f'{ATTESTATION_ENV} must be an absolute path')
        return path
    return directory / 'factory' / ATTESTATION_NAME


def require_attestation(*, directory: Path, path: Path | None = None) -> dict:
    """Require the operator's explicit `auto_topup_disabled` attestation.

    This is a declaration by the operator, not billing evidence read from the
    provider. It exists because the alpha quota response cannot show whether
    automatic top-up is on.
    """
    target = path or attestation_path(directory)
    try:
        raw = json.loads(target.read_text(encoding='utf-8'))
    except FileNotFoundError:
        _refuse(f'no auto-top-up attestation at {target}; operator attestation is required')
    except OSError:
        _refuse(f'auto-top-up attestation at {target} is unreadable')
    except ValueError:
        _refuse(f'auto-top-up attestation at {target} is not valid JSON')
    body = _record(raw, 'attestation')
    if body.get('auto_topup_disabled') is not True:
        _refuse('attestation must state auto_topup_disabled true')
    account = _text(body.get('account'), 'attestation account')
    if not PERMITTED_ACCOUNT:
        _refuse('no permitted Command Code account is configured (SHIPWRIGHT_PERMITTED_ACCOUNT)')
    if account != PERMITTED_ACCOUNT:
        _refuse(f'attestation account {account!r} is not the permitted account')
    _text(body.get('operator'), 'attestation operator')
    _text(body.get('attested_at'), 'attestation attested_at')
    return {'auto_topup_disabled': True, 'account': account, 'path': str(target)}


def require_commandcode(*, directory: Path | None = None, transport=None,
                        attestation: Path | None = None, timeout: float = TIMEOUT_S,
                        now=None) -> dict:
    directory = directory or agent_directory()
    evidence = require_attestation(directory=directory, path=attestation)
    snapshot = commandcode_snapshot(directory=directory, transport=transport,
                                    timeout=timeout, now=now)
    return {**snapshot, 'attestation': evidence}


class CommandCodeAdapter:
    """Adapter instance implementing the provider contract for Command Code."""

    name = PROVIDER
    billing = Billing.INCLUDED_VERIFIED_WINDOW
    # Declared before any request: only undocumented alpha endpoints report
    # allowance, so an entitlement-gated route refuses without calling them.
    entitlement_support = 'unsupported-interface'

    def discovery(self) -> dict:
        return {'models': list(MODELS), 'capabilities': dict(CAPABILITIES)}

    def authenticate(self, *, directory: Path | None = None) -> dict:
        directory = directory or core.agent_directory()
        core.oauth_credential(PROVIDER, directory=directory, fields=('access',))
        # Command Code has no account identity in the credential store; the
        # account is asserted by /alpha/whoami during the entitlement check.
        return {'account': None, 'mechanism': 'oauth'}

    def entitlement(self, *, directory: Path | None = None, transport=None, now=None) -> dict:
        directory = directory or core.agent_directory()
        attestation = require_attestation(directory=directory)
        snapshot = commandcode_snapshot(directory=directory, transport=transport,
                                        timeout=TIMEOUT_S, now=now)
        # Read from the plugin's alpha endpoints, which the plugin documents as
        # internal: the snapshot informs the operator but is not a supported
        # billing interface, so the source is `unsupported-interface` and the
        # policy engine refuses a verified-window route on it.
        return {**snapshot, 'source': 'unsupported-interface', 'attestation': attestation,
                'verification_method': 'provider-alpha-api-read',
                'supported_interface': False,
                'reason': f'{PROVIDER} exposes allowance only through undocumented alpha '
                          f'endpoints; no supported local command reports it'}

    def usage(self, *, directory: Path | None = None, transport=None, now=None) -> dict:
        directory = directory or core.agent_directory()
        snapshot = commandcode_snapshot(directory=directory, transport=transport,
                                        timeout=TIMEOUT_S, now=now)
        return {'cost': snapshot['cost'], 'detail': snapshot['usage']}

    def runtime(self, model: str) -> dict:
        if model not in MODELS:
            core.refuse(f'{PROVIDER} adapter does not serve model {model!r}')
        return {'provider': PROVIDER, 'extension': 'pi-commandcode-provider',
                'extension_entry': 'index.ts'}
