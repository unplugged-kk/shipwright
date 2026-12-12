# Provider adapters

Providers supply models. They are independent of both the harness and the control plane,
and **a harness does not establish billing eligibility**.

## Status

| Route | State | Why |
|---|---|---|
| Command Code | **Blocked** | reports `unsupported-interface`: no supported entitlement interface to read |
| OpenAI Codex | **Blocked** | entitlement `unavailable`: an OAuth login is not proof of included-only billing |
| Anthropic API, Claude Code CLI, Cursor, unverified models | **Disabled** | no verified included-only entitlement |
| Mock providers | **Tests only** | never dispatchable |

These are honest statements about the verified adapters, not a statement about what those
tools can do in general. Enabling a route is an explicit operator decision after
qualification.

## What a provider adapter must establish

For the exact account, connector and model:

1. provider and account identity;
2. authentication mechanism (never the secret);
3. model discovery;
4. a supported, machine-readable entitlement interface;
5. included allowance;
6. applicable usage windows (5-hour, daily, weekly, monthly);
7. purchased-credit status;
8. proof that paid overage cannot be incurred;
9. absence of a hidden metered fallback;
10. freshness of that evidence at dispatch time.

Unknown billing stays unknown. Unsupported entitlement is a refusal. An adapter boolean
saying "included only" is not evidence.

## No fallback, ever

- No API-key fallback when a subscription route refuses.
- No automatic model or account substitution.
- No retry through a different provider to "make progress".

A refusal is recorded as `failure_kind` and settlement proceeds; it does not silently
re-route.

## Reviewer independence

The Reviewer verdict must reference an identity different from the author, which is
enforced. Route distinctness is **not** verified in code: configure the reviewer on a
different provider and treat any temptation to reuse the author's route as a policy
violation rather than a supported mode.

## Adding an adapter

See [`../guides/CUSTOM_PROVIDER.md`](../guides/CUSTOM_PROVIDER.md) and the billing honesty
requirements in [`../limitations/PROVIDER_BILLING.md`](../limitations/PROVIDER_BILLING.md).
