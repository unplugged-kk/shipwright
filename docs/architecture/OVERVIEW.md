# Architecture overview

Shipwright keeps seven boundaries separate. Merging them is the usual way a factory
quietly becomes unsafe, so they are enforced by module boundaries and checked in CI
(`factory/check_imports.py`).

```mermaid
flowchart TB
  CLI["CLI (factory/shipwright)"]
  subgraph CP["Control plane — one of each"]
    J["journal (append-only)"]
    S["scheduler / reserve"]
    A["approval authority"]
    C["custody"]
    E["evidence"]
    D["delivery gate"]
  end
  H["agent harness (Pi)"]
  P["model provider (per route)"]
  X["execution backend (bubblewrap)"]
  R["repository adapter (git)"]
  V["verification system"]
  RV["independent review"]
  CLI --> CP
  S --> H
  H --> P
  S --> V
  V --> X
  S --> R
  RV --> D
  C --> S
  E --> D
```

| Boundary | Owns | Must not own |
|---|---|---|
| Control plane | lifecycle, journal, scheduler, approvals, custody, evidence, delivery | model calls, process signals it did not start |
| Agent harness | model session protocol, argv, tool policy, capture parsing | approvals, delivery, another harness's session |
| Model provider | identity, entitlement, billing, usage | approval authority, workspace state |
| Execution backend | OS process, workspace, sandbox, resource limits | task state, evidence verdicts |
| Repository adapter | Git identity, worktrees, profiles | approval, verification policy |
| Verification | exact candidate inputs, commands, sandbox evidence | delivery decision |
| Review & delivery | independent verdict, exact-SHA approval | re-running tests to "fix" a verdict |

## The one hard rule

A model response can never:

- authorise a shell command,
- approve a plan,
- bypass or skip verification,
- approve delivery.

Those are code paths gated by an operator or by deterministic evidence, not by anything a
model wrote.

## Module map

| File | Role |
|---|---|
| `factory/shipwright` | CLI, store, transactions, dispatch |
| `factory/shipwright_flow.py` | lifecycle, gates, reserve, settle, custody helpers |
| `factory/shipwright_worker.py` | harness launch, capture parsing, quiescence, custody markers |
| `factory/shipwright_harness.py` | Pi adapter: argv, child environment, tool policy |
| `factory/shipwright_process.py` | `/proc` identity, members, quiescence |
| `factory/shipwright_evidence.py` | input digest, sandboxed verification, delivery gate |
| `factory/shipwright_security.py` | Git boundary, Bubblewrap mounts, filter neutralisation |
| `factory/shipwright_providers.py` | provider registry, entitlement, conformance |
| `factory/shipwright_provider_codex.py` | Codex adapter (blocked: entitlement unavailable) |
| `factory/shipwright_quota.py` | usage accounting and entitlement interfaces |
| `factory/shipwright_progress.py` | report-only progress observation |
| `factory/shipwright_telemetry.py` | journal-derived milestones and trace export |

## Further reading

- [`CONTROL_PLANE.md`](CONTROL_PLANE.md) · [`LIFECYCLE.md`](LIFECYCLE.md) ·
  [`SCHEDULER.md`](SCHEDULER.md)
- [`JOURNAL_AND_RECOVERY.md`](JOURNAL_AND_RECOVERY.md) · [`WORKERS.md`](WORKERS.md)
- [`HARNESS_ADAPTERS.md`](HARNESS_ADAPTERS.md) · [`PROVIDER_ADAPTERS.md`](PROVIDER_ADAPTERS.md)
- [`EXECUTION_BACKENDS.md`](EXECUTION_BACKENDS.md) · [`REPOSITORY_ADAPTERS.md`](REPOSITORY_ADAPTERS.md)
- [`VERIFICATION_AND_EVIDENCE.md`](VERIFICATION_AND_EVIDENCE.md) ·
  [`SECURITY_MODEL.md`](SECURITY_MODEL.md) · [`OBSERVABILITY.md`](OBSERVABILITY.md) ·
  [`DELIVERY.md`](DELIVERY.md)
