# Provider billing honesty

Shipwright refuses to guess about money.

## The rule

A route may dispatch only when its adapter can establish, for the **exact account,
connector and model**, that the call is covered by an included allowance and cannot incur
paid overage or a hidden metered fallback. If that cannot be established, the entitlement is
**unknown** and dispatch is refused.

An adapter boolean or an operator-supplied attestation is a signal, not proof. Where the
provider exposes no supported, machine-readable entitlement interface, the honest answer is
`unsupported-interface` — which is what the Command Code adapter reports.

## What is checked

1. provider and account identity;
2. authentication mechanism;
3. model identity;
4. supported entitlement interface;
5. included allowance;
6. usage windows (5-hour, daily, weekly, monthly);
7. purchased-credit status;
8. proof of no paid overage;
9. no hidden metered fallback;
10. freshness at dispatch time.

## Current state of the routes in this repository

| Route | Reported state |
|---|---|
| Command Code adapter | `unsupported-interface` — no entitlement surface to read |
| Codex adapter | `unavailable` — an OAuth login is not billing evidence |
| Everything else | disabled in the shipped example configuration |

The project ships **no working credentials and no personal subscription details**.
`config/routes.example.json` is disabled with a placeholder account, and the built-in
default declares both shipped adapters enabled *only* so their refusal is visible: each
refuses at preflight. An account is additionally gated by `SHIPWRIGHT_PERMITTED_ACCOUNT`,
which is empty by default, so nothing can be billed without an operator setting it.

## What Shipwright will never do

- Fall back to an API key when a subscription route refuses.
- Switch model or account automatically.
- Retry a refused call through a metered path.
- Enable overage, buy credits, or top up an allowance.
- Treat a billing attestation as machine-verified entitlement.

## For providers and adapter authors

If your provider exposes a documented entitlement surface, implement it and add conformance
fixtures. If it does not, ship the adapter reporting `unsupported-interface` — that is a
useful, honest contribution, and it is exactly what this project does today.

See [`../guides/CUSTOM_PROVIDER.md`](../guides/CUSTOM_PROVIDER.md).
