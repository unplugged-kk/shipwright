# Writing a provider adapter

A provider adapter establishes identity and entitlement, and dispatches one model call. It
never decides approvals and never affects another provider.

## Honesty requirement first

Before writing code, decide whether you can establish, for the exact account and model:

identity, authentication mechanism, a machine-readable entitlement interface, included
allowance, usage windows, credit status, absence of paid-overage exposure, absence of a
hidden metered fallback, and freshness of that evidence at dispatch.

If any of these is unknown, the adapter must report entitlement as **unknown** and refuse
dispatch. That is a valid, useful outcome. A route that "works" but might bill the user is
not a working route.

## Interface

Look at `factory/shipwright_providers.py` (registry, entitlement, conformance helpers),
`factory/shipwright_provider_codex.py` (a real adapter that currently reports
`unavailable`), and `factory/shipwright_quota.py` (entitlement interfaces and usage).

Implement:

The real contract (see `PROVIDER_ADAPTERS` in `factory/shipwright_providers.py`) is:

| Member | Purpose |
|---|---|
| `name` | adapter identifier used by the routing file |
| `billing` | the billing posture this adapter claims |
| `discovery` | enumerate what the account can actually use |
| `authenticate` | establish account identity; never return the secret |
| `entitlement` | read the provider's own entitlement surface |
| `usage` | attributed usage, or an explicit "unknown" |
| `runtime` | how the harness child process is configured for this provider |

## Rules

- No API-key fallback when a subscription route refuses.
- No automatic model or account substitution.
- No silent retry through a metered path.
- Never store credentials in repository configuration or in the journal.
- Reviewer independence must remain possible: two distinct routes must be configurable.

## Conformance

Run the provider suite offline with fixtures:

```bash
python3 -B factory/test-shipwright-providers.py
```

Add fixtures for your adapter covering: authentication failure, unsupported entitlement
interface, unknown billing, overage exposure, model unavailability, and a successful
included-only dispatch. Then have the change independently reviewed before enabling the
route in any shared configuration.

## Enabling a route

Ship a disabled example with placeholder accounts
([`../../config/routes.example.json`](../../config/routes.example.json)). Enabling is an
operator action performed against their own account, not something the project ships.
