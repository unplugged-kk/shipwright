#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Provider-neutral routing core: contract, registry, policy engine, dispatch guard.

The factory core knows nothing about a vendor. It knows about *routes*: a role
(Scout, Planner, Ship, Reviewer) resolves to a route declared in a JSON config,
that route names a provider, an account and a model, and the provider names an
adapter. Everything vendor-specific - endpoint, credential shape, quota parsing,
required extension package - lives behind the adapter contract below.

Adding a provider means: write an adapter, register it in the adapter map, add it
to the routes file, pass the conformance suite. It never means editing the task
lifecycle, approvals, sandbox, scheduler or delivery code.

The contract is deliberately small and duck-typed; what makes it a contract is
the conformance suite in `test-shipwright-providers.py`, not an ABC's shape.

    Adapter
      name: str                      unique adapter key, also the config key
      billing: Billing               declared billing class it can verify
      discovery() -> dict            {"models": [...], "capabilities": {...}}
      authenticate(*, directory)     -> {"account": str, "mechanism": str}
      entitlement(*, directory, transport, now) -> normalized evidence
      usage(*, directory, transport, now) -> {"cost": str, "detail": dict}
      runtime(model) -> dict         {"provider": str, "extension": str|None,
                                      "extension_entry": str}

A provider that cannot verify its billing exposure must report it, not guess:
the policy engine requires fresh machine-verified included-only eligibility
for every dispatch. Authentication, an unsupported source and a quota
snapshot alone do not establish that billing property.
"""
from __future__ import annotations

import fcntl
import json
import os
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path

CONFIG_NAME = 'shipwright_routes.json'
CONFIG_ENV = 'SHIPWRIGHT_ROUTES'
ROLES = ('scout', 'planner', 'ship', 'reviewer')
LOCK_DIR = 'locks'
TIMEOUT_S = 15.0
MAX_BYTES = 256 * 1024


class Refusal(Exception):
    """A pre-dispatch refusal: nothing launched, nothing billed, nothing consumed.

    The message is bounded and redacted by construction: adapters must never put
    a credential or a raw provider body in it.
    """


class Contention(Refusal):
    """The local provider slot is already occupied."""


def refuse(reason: str, error=Refusal) -> None:
    raise error(' '.join(str(reason).split())[:300])


class Billing:
    """Billing classes a route can declare. Only some may be dispatched."""

    INCLUDED_SUBSCRIPTION = 'included-subscription'
    INCLUDED_VERIFIED_WINDOW = 'included-with-verified-window'
    FREE_TIER = 'free-tier'
    PREPAID_CREDITS = 'prepaid-credits'
    METERED_API = 'metered-api'
    OPERATOR_ATTESTED = 'operator-attested'
    UNKNOWN = 'unknown'

    ALL = (INCLUDED_SUBSCRIPTION, INCLUDED_VERIFIED_WINDOW, FREE_TIER,
           PREPAID_CREDITS, METERED_API, OPERATOR_ATTESTED, UNKNOWN)
    # Subscription-first policy: only these may be dispatched without a separate
    # metered-billing authorisation and an enforceable monetary cap.
    SUBSCRIPTION_SAFE = (INCLUDED_SUBSCRIPTION, INCLUDED_VERIFIED_WINDOW, FREE_TIER)


STATUSES = ('enabled', 'disabled', 'awaiting-verification', 'unavailable')


class Route:
    """One resolved role -> provider/account/model assignment."""

    __slots__ = ('role', 'high_risk', 'provider', 'account', 'model', 'adapter',
                 'billing', 'capabilities', 'preflight', 'status', 'reason')

    def __init__(self, role, high_risk, provider, account, model, adapter, billing,
                 capabilities, preflight, status, reason):
        self.role = role
        self.high_risk = high_risk
        self.provider = provider
        self.account = account
        self.model = model
        self.adapter = adapter
        self.billing = billing
        self.capabilities = tuple(capabilities)
        self.preflight = tuple(preflight)
        self.status = status
        self.reason = reason

    def as_dict(self) -> dict:
        return {'role': self.role, 'high_risk': self.high_risk, 'provider': self.provider,
                'account': self.account, 'model': self.model, 'adapter': self.adapter,
                'billing': self.billing, 'capabilities': list(self.capabilities),
                'preflight': list(self.preflight), 'status': self.status,
                'reason': self.reason}

    def __repr__(self) -> str:  # keeps failure messages readable
        return f'Route({self.role}{"/high" if self.high_risk else ""}: {self.provider}/{self.model})'


def _adapter_registry() -> dict:
    """Lazily import adapters so the core never imports a vendor at module load.

    Tests register extra adapters here; that is the whole extension point.
    """
    from shipwright_provider_codex import CodexAdapter
    from shipwright_quota import CommandCodeAdapter

    return {'commandcode': CommandCodeAdapter, 'openai-codex': CodexAdapter}


_ADAPTERS: dict = {}


def adapters() -> dict:
    for name, factory in _adapter_registry().items():
        _ADAPTERS.setdefault(name, factory)
    return _ADAPTERS


def register_adapter(name: str, factory, *, replace: bool = False) -> None:
    """Register an adapter under a config key.

    This is the extension point for a new provider and for tests. `replace`
    exists so a test fixture can swap an adapter without leaking into the next
    test.
    """
    if not isinstance(name, str) or not name:
        refuse('adapter registration needs a non-empty name')
    adapters()
    if name in _ADAPTERS and not replace:
        refuse(f'adapter {name!r} is already registered')
    _ADAPTERS[name] = factory


def _default_config_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            refuse(f'{CONFIG_ENV} must be an absolute path')
        return path
    return Path(__file__).resolve().with_name(CONFIG_NAME)


ENTITLEMENT_FIELDS = ('plan', 'plan_status', 'monthly_credits', 'purchased_credits',
                      'free_credits', 'windows', 'verification_method',
                      'supported_interface', 'included_only', 'observed_at', 'reason')


def normalize_entitlement(evidence: dict, route: 'Route') -> dict:
    """Copy only whitelisted, non-secret entitlement fields into the audit record.

    `status` is `verified` only for a machine-verified source; anything else
    (including an adapter that reports `unavailable`) is `unverified`. An operator
    attestation is carried under its own key and never raises `status`.
    """
    source = evidence.get('source', 'unavailable')
    record = {'provider': route.provider, 'adapter': route.adapter,
              'account': evidence.get('account'), 'source': source,
              'status': 'verified' if source == 'machine-verified' else 'unverified',
              'validity': 'this-dispatch-only'}
    for key in ENTITLEMENT_FIELDS:
        if evidence.get(key) is not None:
            record[key] = evidence[key]
    attestation = evidence.get('attestation')
    if isinstance(attestation, dict):
        record['operator_attestation'] = {k: attestation[k] for k in (
            'auto_topup_disabled', 'account', 'operator', 'attested_at') if k in attestation}
    return record


class Registry:
    """Loaded routes plus the policy engine that decides eligibility."""

    def __init__(self, config: dict, *, adapters_map: dict | None = None, source: str = ''):
        if config.get('version') != 1:
            refuse('provider routes config must declare version 1')
        self.source = source
        self._adapters = adapters_map if adapters_map is not None else adapters()
        self.providers = self._providers(config)
        self.accounts = self._accounts(config)
        self._routes = self._routes(config)

    # --- config validation --------------------------------------------------

    def _providers(self, config: dict) -> dict:
        providers = config.get('providers')
        if not isinstance(providers, dict) or not providers:
            refuse('routes config declares no providers')
        resolved = {}
        for name, spec in providers.items():
            if not isinstance(spec, dict):
                refuse(f'provider {name!r} is not an object')
            adapter_key = spec.get('adapter')
            if adapter_key not in self._adapters:
                refuse(f'provider {name!r} names unknown adapter {adapter_key!r}')
            billing = spec.get('billing')
            if billing not in Billing.ALL:
                refuse(f'provider {name!r} declares unknown billing class {billing!r}')
            status = spec.get('status', 'enabled')
            if status not in STATUSES:
                refuse(f'provider {name!r} declares unknown status {status!r}')
            resolved[name] = {'adapter': adapter_key, 'billing': billing,
                              'status': status, 'reason': spec.get('reason'),
                              'extension': spec.get('extension')}
        return resolved

    def _accounts(self, config: dict) -> dict:
        accounts = config.get('accounts', {})
        if not isinstance(accounts, dict):
            refuse('accounts must be an object')
        resolved = {}
        for name, spec in accounts.items():
            if not isinstance(spec, dict) or 'provider' not in spec:
                refuse(f'account {name!r} must declare its provider')
            if spec['provider'] not in self.providers:
                refuse(f'account {name!r} names unknown provider {spec["provider"]!r}')
            if spec.get('identity') is not None and not isinstance(spec['identity'], str):
                # null is allowed: the credential carries the identity, and the
                # adapter reports it (recorded, not asserted).
                refuse(f'account {name!r} identity must be a string or null')
            resolved[name] = {'provider': spec['provider'],
                              'identity': spec.get('identity'),
                              'agent_dir': spec.get('agent_dir')}
        return resolved

    def _routes(self, config: dict) -> dict:
        routes = config.get('routes')
        if not isinstance(routes, dict):
            refuse('routes config declares no routes')
        resolved = {}
        for role, spec in routes.items():
            if role not in ROLES:
                refuse(f'route declares unknown role {role!r}')
            if not isinstance(spec, dict):
                refuse(f'route {role!r} is not an object')
            for key in spec:
                if key not in ('normal', 'high_risk'):
                    refuse(f'route {role!r} declares unknown key {key!r}')
            for variant in ('normal', 'high_risk'):
                if variant in spec:
                    resolved[(role, variant == 'high_risk')] = self._route(
                        role, variant == 'high_risk', spec[variant])
        return resolved

    def _route(self, role: str, high_risk: bool, spec: dict) -> Route:
        if not isinstance(spec, dict):
            refuse(f'route {role!r} variant is not an object')
        allowed = {'provider', 'account', 'model', 'capabilities', 'preflight',
                   'status', 'reason', 'billing'}
        unknown = set(spec) - allowed
        if unknown:
            refuse(f'route {role!r} declares unknown keys {sorted(unknown)}')
        provider = spec.get('provider')
        if provider not in self.providers:
            refuse(f'route {role!r} names unknown provider {provider!r}')
        account = spec.get('account')
        if account not in self.accounts:
            refuse(f'route {role!r} names unknown account {account!r}')
        if self.accounts[account]['provider'] != provider:
            refuse(f'route {role!r} account {account!r} belongs to another provider')
        model = spec.get('model')
        if not isinstance(model, str) or not model.strip():
            refuse(f'route {role!r} declares no model')
        status = spec.get('status', 'enabled')
        if status not in STATUSES:
            refuse(f'route {role!r} declares unknown status {status!r}')
        capabilities = spec.get('capabilities', [])
        if not isinstance(capabilities, list) or not all(isinstance(c, str) for c in capabilities):
            refuse(f'route {role!r} capabilities must be a list of strings')
        preflight = spec.get('preflight', [])
        if not isinstance(preflight, list) or not all(isinstance(p, str) for p in preflight):
            refuse(f'route {role!r} preflight must be a list of strings')
        for check in preflight:
            if check not in ('authenticate', 'entitlement', 'usage'):
                refuse(f'route {role!r} declares unknown preflight check {check!r}')
        billing = spec.get('billing', self.providers[provider]['billing'])
        if billing not in Billing.ALL:
            refuse(f'route {role!r} declares unknown billing class {billing!r}')
        return Route(role, high_risk, provider, account, model,
                     self.providers[provider]['adapter'], billing, capabilities,
                     preflight, status, spec.get('reason'))

    # --- resolution ---------------------------------------------------------

    def route(self, role: str, *, high_risk: bool = False) -> Route:
        """Resolve a role to an enabled route, or refuse. Never substitutes."""
        if role not in ROLES:
            refuse(f'unknown role {role!r}; known roles: {", ".join(ROLES)}')
        route = self._routes.get((role, bool(high_risk)))
        if route is None:
            if high_risk:
                refuse(f'no high-risk route for role {role!r}')
            refuse(f'no route for role {role!r}')
        if route.status != 'enabled':
            refuse(f'route {route!r} is {route.status}: {route.reason or "not enabled"}')
        provider = self.providers[route.provider]
        if provider['status'] != 'enabled':
            refuse(f'provider {route.provider!r} is {provider["status"]}: '
                   f'{provider["reason"] or "not enabled"}')
        return route

    def routes(self) -> list:
        """Every declared route, enabled or not, for reporting."""
        return list(self._routes.values())

    def adapter(self, route: Route):
        factory = self._adapters[route.adapter]
        return factory() if callable(factory) else factory

    def runtime(self, route: Route) -> dict:
        """Provider runtime facts the launcher needs: pi provider id and extension."""
        adapter = self.adapter(route)
        runtime = adapter.runtime(route.model)
        if not isinstance(runtime, dict) or 'provider' not in runtime:
            refuse(f'adapter {route.adapter!r} returned no runtime for {route.model!r}')
        if runtime['provider'] != route.provider:
            refuse(f'adapter {route.adapter!r} would launch {runtime["provider"]!r}, '
                   f'not the declared provider {route.provider!r}')
        extension = runtime.get('extension') or self.providers[route.provider]['extension']
        return {'provider': runtime['provider'], 'extension': extension,
                'extension_entry': runtime.get('extension_entry', 'index.ts')}

    # --- policy engine ------------------------------------------------------

    def preflight(self, route: Route, *, directory: Path | None = None,
                  transport=None, now=None) -> dict:
        """Run the declared checks and return an auditable decision.

        Raises Refusal when the route may not be dispatched. The returned decision
        only ever contains normalized fields: no raw provider body, no credential.
        """
        adapter = self.adapter(route)
        declared = adapter.billing
        if declared != route.billing:
            refuse(f'route {route!r} declares {route.billing} but adapter '
                   f'{route.adapter!r} reports {declared}')
        if route.billing not in Billing.SUBSCRIPTION_SAFE:
            refuse(f'route {route!r} billing is {route.billing}; subscription-only '
                   f'dispatch requires one of {", ".join(Billing.SUBSCRIPTION_SAFE)}')
        decision = {
            'provider': route.provider, 'account': route.account, 'model': route.model,
            'adapter': route.adapter, 'billing': route.billing,
            'role': route.role, 'high_risk': route.high_risk,
            'checks': [], 'capabilities_satisfied': [],
            'quota_source': 'unavailable', 'cost': 'unknown',
            'dispatch_attempted': False, 'rejected': None,
            'observed_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now)),
        }
        discovery = adapter.discovery()
        models = discovery.get('models') or []
        if route.model not in models:
            refuse(f'route {route!r} names model {route.model!r} that adapter '
                   f'{route.adapter!r} does not report as available')
        supported = set((discovery.get('capabilities') or {}).get('supported') or ())
        unsupported = set((discovery.get('capabilities') or {}).get('unsupported') or ())
        for capability in route.capabilities:
            if capability in unsupported or capability not in supported:
                refuse(f'route {route!r} requires unsupported capability {capability!r}')
            decision['capabilities_satisfied'].append(capability)
        # Route configuration can add checks, not remove the financial gate.
        for check in dict.fromkeys(('authenticate', 'entitlement', *route.preflight)):
            if check == 'authenticate':
                identity = adapter.authenticate(directory=directory)
                account = self.accounts[route.account]
                # An adapter that cannot read the account from the credential
                # reports None; the identity is then asserted by the entitlement
                # check, where the provider states who the account is.
                observed_identity = identity.get('account')
                if account['identity'] and observed_identity and observed_identity != account['identity']:
                    refuse(f'account identity {observed_identity!r} is not the '
                           f'configured identity {account["identity"]!r}')
                if observed_identity:
                    decision['account_observed'] = observed_identity
                decision['checks'].append({'check': 'authenticate', 'mechanism':
                                           identity.get('mechanism'), 'ok': True})
            elif check == 'entitlement':
                declared_source = getattr(adapter, 'entitlement_support', 'machine-verified')
                if declared_source != 'machine-verified':
                    # Refuse before any request: an adapter that declares it
                    # cannot verify allowance must not be asked for it either.
                    refuse(f'route {route!r} declares {route.billing} but adapter '
                           f'{route.adapter!r} reports entitlement source '
                           f'{declared_source!r}; only a machine-verified source qualifies')
                evidence = adapter.entitlement(directory=directory, transport=transport,
                                               now=now)
                identity = self.accounts[route.account]['identity']
                observed = evidence.get('account')
                authenticated = decision.get('account_observed')
                if ((identity and (observed or authenticated) != identity)
                        or (observed and authenticated and observed != authenticated)):
                    refuse(f'route {route!r} entitlement does not match the authenticated account')
                decision['quota_source'] = evidence.get('source', 'unavailable')
                if evidence.get('source') != 'machine-verified':
                    # A verified-window route promises a verified allowance. An
                    # unsupported, attested or absent source cannot satisfy it,
                    # and nor can an included-subscription route that asked for
                    # an entitlement it cannot verify.
                    refuse(f'route {route!r} declares {route.billing} but adapter '
                           f'{route.adapter!r} reports entitlement source '
                           f'{evidence.get("source", "unavailable")!r}; only a '
                           f'machine-verified source qualifies')
                if evidence.get('included_only') is not True:
                    refuse(f'route {route!r} cannot establish included-only billing')
                decision['entitlement'] = normalize_entitlement(evidence, route)
                if evidence.get('cost') is not None:
                    decision['cost'] = str(evidence['cost'])
                if observed:
                    decision['account_observed'] = observed
                decision['checks'].append({'check': check, 'ok': True,
                                           'source': decision['quota_source']})
            elif check == 'usage':
                usage = adapter.usage(directory=directory, transport=transport, now=now)
                decision['cost'] = usage.get('cost', 'unknown')
                decision['checks'].append({'check': 'usage', 'ok': True})
            else:
                refuse(f'unknown preflight check {check!r}')
        return decision

    def guard(self, route: Route, *, directory: Path | None = None, transport=None,
              now=None) -> 'Guard':
        """Take the provider lock, then preflight under it.

        The lock is held for the whole worker run so two local workers cannot both
        pass the same snapshot. Contention refuses rather than blocking.
        """
        directory = Path(directory or agent_directory()).expanduser()
        if not directory.is_absolute():
            refuse('Pi agent directory must be absolute')
        fd, path = _lock_file(route.provider, directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            refuse(f'another factory worker on this machine holds the '
                   f'{route.provider} lock ({path.name})', Contention)
        try:
            decision = self.preflight(route, directory=directory, transport=transport, now=now)
        except BaseException:
            os.close(fd)
            raise
        return Guard(fd, route, decision)


def agent_directory(override: str | Path | None = None) -> Path:
    raw = override or os.environ.get('PI_CODING_AGENT_DIR') or (Path.home() / '.pi' / 'agent')
    path = Path(raw).expanduser()
    if not path.is_absolute():
        refuse('Pi agent directory must be absolute')
    return path


# --- shared provider infrastructure ----------------------------------------
# The credential store and the HTTP client are provider-neutral: adapters use
# them, and nothing here names a vendor.

def credential_store(directory: Path) -> dict:
    path = directory / 'auth.json'
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        refuse(f'no Pi credential store at {path}')
    except OSError:
        refuse(f'Pi credential store at {path} is unreadable')
    except ValueError:
        refuse(f'Pi credential store at {path} is not valid JSON')
    if not isinstance(raw, dict):
        refuse(f'Pi credential store at {path} is not an object')
    return raw


def oauth_credential(provider: str, *, directory: Path, fields: tuple[str, ...] = ('access',)) -> dict:
    """Return a provider's oauth entry after checking only its shape.

    Field values are never returned to callers, logged, or put in a refusal.
    """
    entry = credential_store(directory).get(provider)
    if not isinstance(entry, dict):
        refuse(f'no {provider} credential in the Pi agent directory')
    if entry.get('type') != 'oauth':
        refuse(f'{provider} credential is not an oauth credential')
    for field in fields:
        value = entry.get(field)
        if not isinstance(value, str) or not value.strip():
            refuse(f'{provider} credential has no usable {field} field')
    return entry


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def https_transport(url: str, headers: dict, timeout: float = TIMEOUT_S) -> tuple[str, int, bytes]:
    """GET one document; never forward a credential to a redirect destination."""
    request = urllib.request.Request(url, headers=headers, method='GET')
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl.create_default_context()),
                                         _NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.geturl(), int(response.status), response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        with exc:
            try:
                body = exc.read(MAX_BYTES + 1)
            except Exception:  # A broken error body must not mask the status.
                body = b''
            return exc.geturl() or url, int(exc.code), body
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, 'reason', exc)
        refuse(f'provider request failed: {type(reason).__name__}')


def _lock_file(provider: str, directory: Path) -> tuple[int, Path]:
    folder = directory / 'factory' / LOCK_DIR
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / f'{provider}.lock'
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
        refuse(f'cannot open the {provider} provider lock at {path}')
    os.fchmod(fd, 0o600)
    return fd, path


class Guard:
    """A held provider lock plus the decision that authorised this dispatch."""

    def __init__(self, fd: int | None, route: Route, decision: dict):
        self._fd = fd
        self.route = route
        self.decision = decision

    @property
    def provider(self) -> str:
        return self.route.provider

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None


_REGISTRY: Registry | None = None


def registry(path: str | Path | None = None) -> Registry:
    """Load (and cache) the route registry from config."""
    global _REGISTRY
    if path is not None:
        return Registry(_read(Path(path)), source=str(path))
    if _REGISTRY is None:
        config_path = _default_config_path()
        _REGISTRY = Registry(_read(config_path), source=str(config_path))
    return _REGISTRY


def reset_registry() -> None:
    """Drop the cached registry (tests, and after changing SHIPWRIGHT_ROUTES)."""
    global _REGISTRY
    _REGISTRY = None


def _read(path: Path) -> dict:
    try:
        config = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        refuse(f'no provider routes config at {path}')
    except OSError:
        refuse(f'provider routes config at {path} is unreadable')
    except ValueError:
        refuse(f'provider routes config at {path} is not valid JSON')
    if not isinstance(config, dict):
        refuse(f'provider routes config at {path} is not an object')
    return config
