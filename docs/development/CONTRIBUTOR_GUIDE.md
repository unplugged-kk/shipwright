# Contributor guide

## Where things live

```
bin/shipwright          POSIX shim; the real entry point is factory/shipwright
factory/                the whole product: control plane, adapters, tests
tools/check_docs.py     documentation link check
config/                 example configuration (all routes disabled)
docs/                   this documentation
```

## Reading order for a first contribution

1. [`../architecture/OVERVIEW.md`](../architecture/OVERVIEW.md) — the seven boundaries
2. [`../architecture/LIFECYCLE.md`](../architecture/LIFECYCLE.md) — states and gates
3. `factory/shipwright_flow.py` — the authority you are most likely touching
4. [`TESTING.md`](TESTING.md) — how to prove the change

## Change acceptance criteria

- Stays inside the existing boundaries; adds no second journal, scheduler, approval
  authority or delivery gate.
- Fails closed. A new refusal beats a new fallback.
- Has a test that fails before it. Negative cases included.
- Standard library only; no new runtime dependency without discussion.
- Documentation updated in the same change, including
  [`../../CHANGELOG.md`](../../CHANGELOG.md) under `Unreleased`.
- No secrets, no personal account identifiers, no machine-specific paths in code, tests or
  examples.

## Review checklist used by maintainers

- Could a model response affect an approval, a test decision or delivery through this change?
- Does any refusal path now print a success line?
- Is any state advanced before the journal commits?
- Does the change widen `--scope` semantics or the test-command contract?
- Are new instructions to the agent also enforced in code, or only requested in a prompt?
  (Only the former counts.)

## Commit and PR style

Conventional prefixes (`feat:`, `fix:`, `docs:`, `chore:`), one logical change per PR, a body
explaining the *why*. No tool co-author attributions. Do not bump versions or edit generated
files.

## Getting help

Open a discussion or an issue. For anything security-related, use the private channel in
[`../../SECURITY.md`](../../SECURITY.md).
