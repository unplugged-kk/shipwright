# Testing

Everything is offline and deterministic. No test may call a paid model, contact a provider
API, or write to a user's repository.

## Commands

```bash
make test          # full offline suite (Linux)
make test-fast     # suites that need no Bubblewrap
make sandbox       # candidate-test containment (Linux + Bubblewrap)
make mutations     # verify the suite catches 8 injected defects
make journal-faults# journal fault injection
make imports       # import-boundary check
make docs          # documentation link check
make check         # imports + test + docs (what CI runs)
```

## Suites

| File | Covers |
|---|---|
| `factory/test-shipwright-scheduler.py` | lifecycle, reserve, approvals, custody, reconciliation |
| `factory/test-shipwright-workers.py` | launch, session identity, capture parsing, publication, quiescence |
| `factory/test-shipwright-evidence.py` | input digests, snapshots, drift, delivery gate |
| `factory/test-shipwright-sandbox.py` | Bubblewrap mounts, filter neutralisation, containment |
| `factory/test-shipwright-repos.py` | registration, profiles, repository continuity |
| `factory/test-shipwright-cli.py` | command translation, store transactions, refusals |
| `factory/test-shipwright-providers.py` | entitlement, conformance, no-fallback |
| `factory/test-shipwright-quota.py` | usage accounting and entitlement interfaces |
| `factory/test-shipwright-inbox.py` | durable supervisor notices |
| `factory/test-shipwright-telemetry.py` | milestone projection and trace export |
| `factory/test-shipwright-journal-faults.py` | injection of unreachable-by-filesystem failures |
| `factory/test-shipwright-mutations.py` | mutation coverage of the behavioural assertions |
| `factory/test-shipwright-model-smoke.py` | **opt-in**, cost-authorised live smoke test |

## Determinism rules

- Use `tempfile` fixtures; never touch a real user repository.
- No network, no clock-dependent assertions beyond bounded tolerance, no reliance on
  host-specific paths.
- Every test restores what it changes.

## Writing a regression

A behaviour change needs a test that **fails before the fix**. Reproduce first, then fix the
root cause, then keep the test. Negative tests matter more than happy paths here: most of
this project's value is in what it refuses.

## Mutation coverage

`make mutations` injects eight defects (duplicate ownership, dependency ordering, role
tools, exact ack, recovery idempotency, evidence SHA, reviewer independence, delivery gate)
and fails if any goes undetected. If you weaken an assertion, a mutation will notice.

## Live model tests

`factory/test-shipwright-model-smoke.py` is the only test that may spend money. It is opt-in
(`SHIPWRIGHT_LIVE_SMOKE=1`) and must be run deliberately with a cost-authorised route. It is
never part of `make check`.
