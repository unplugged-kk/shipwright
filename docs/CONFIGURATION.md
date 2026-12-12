# Configuration

Shipwright is configured by a small number of explicit inputs. It reads **no
credentials** and never writes secrets to the journal.

## Environment variables

| Variable | Purpose |
|---|---|
| `SHIPWRIGHT_STORE` | store directory (default `./.shipwright`) |
| `SHIPWRIGHT_RUNTIME` | per-machine runtime dir for worker launch records and heartbeats |
| `SHIPWRIGHT_ROUTES` | path to the routing file (providers, models, approvals) |
| `SHIPWRIGHT_PI_BIN` | explicit path to the Pi harness binary |
| `SHIPWRIGHT_LOCK_TIMEOUT` | store lock acquisition timeout in seconds |
| `SHIPWRIGHT_MAX_DIFF_BYTES` | cap on a candidate diff recorded in evidence |
| `SHIPWRIGHT_BILLING_ATTESTATION` | operator-supplied billing attestation for a route |
| `SHIPWRIGHT_PROGRESS` | enable report-only progress capture |
| `SHIPWRIGHT_TEST_SANDBOX` | test seam only; cannot produce managed evidence |
| `SHIPWRIGHT_TEST_HOOK`, `SHIPWRIGHT_CRASH_AFTER` | fault injection used by the test suite |

Custody markers are stored per **Git common directory** (`<common>/.shipwright-custody`),
not in the runtime dir, so a hold taken through one worktree blocks every worktree of
that repository until it is released with evidence.

## Store

```
.shipwright/
  tasks.tsv        task rows (state, scope, worker, evidence refs)
  gates.tsv        approval gate decisions
  events.tsv       append-only journal (source of truth, replayed on open)
  repos.json       registered repository profiles
  journal/         journal segments
  workers/         per-run runtime records and heartbeats
  evidence/        retained evidence references (operator custody proof)
```

The journal is authoritative. Tables are a projection rebuilt by replay; never edit them
by hand.

## Repository profile

A profile pins the engineering contract for one target repository:
label, canonical path, HEAD at approval, test commands, timeout and review risk.

```bash
./bin/shipwright repo add myapp /path/to/myapp --profile ./config/profile.example.json
./bin/shipwright repo show myapp
./bin/shipwright repo refresh myapp      # re-issue at a new HEAD, same identity
```

Registration also pins the repository's Git common-directory identity (path, device,
inode), so replacing the repository at the same path is refused.

## Routes: providers and models

Routing lives in a JSON file (`SHIPWRIGHT_ROUTES`). The shipped example,
[`../config/routes.example.json`](../config/routes.example.json), has **every route
disabled** and placeholder accounts. Nothing in it authenticates anything.

A route is only usable when its adapter can establish, for the exact account, connector
and model: identity, authentication mechanism, supported entitlement interface, included
allowance, usage windows, purchased-credit status, and that no metered overage or silent
fallback can be incurred. Where billing is unknown, it stays unknown and dispatch is
refused.

**A harness does not establish billing eligibility, and an OAuth login does not prove
included-only entitlement.** See [`limitations/PROVIDER_BILLING.md`](limitations/PROVIDER_BILLING.md).

## Harness configuration

Pi is the default harness. Shipwright locates it via `SHIPWRIGHT_PI_BIN`, then `pi` on
`PATH`. Each role gets a fixed tool policy; the reviewer is not given edit tools. A
future harness must implement the contract in
[`architecture/HARNESS_ADAPTERS.md`](architecture/HARNESS_ADAPTERS.md) and pass its
conformance suite before being described as supported.

## What is deliberately not configurable

- The approval authority, the delivery gate, the scheduler and the journal are singular.
  There is no option to add a second one.
- A model response cannot authorise shell execution, approve a plan, bypass tests or
  approve delivery. There is no setting that changes this.
- Containment cannot be disabled to make verification "work" on an unsupported platform.
