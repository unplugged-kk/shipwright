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
| `SHIPWRIGHT_BILLING_ATTESTATION` | path to an operator auto-top-up attestation for a route |
| `SHIPWRIGHT_PERMITTED_ACCOUNT` | the only provider account this host may bill (read once at process start; empty means "none permitted") |
| `SHIPWRIGHT_PROGRESS` | enable report-only progress capture |
| `SHIPWRIGHT_TEST_SANDBOX` | test seam only; cannot produce managed evidence |
| `SHIPWRIGHT_TEST_HOOK`, `SHIPWRIGHT_CRASH_AFTER` | fault injection used by the test suite |

Custody markers are stored per **Git common directory** (`<common>/.shipwright-custody`),
not in the runtime dir, so a hold taken through one worktree blocks every worktree of
that repository until it is released with evidence.

## Store

```
.shipwright/
  tasks.tsv            task rows (managed state is a fold over events)
  gates.tsv            approval gate decisions
  events.tsv           append-only event log
  repos.json           registered repository profiles
  workers/             per-run launch records and heartbeats
  custody-evidence/    retained operator evidence for custody releases
```

Writes are transactional: a command records the files it will change, commits them, then
clears the record, so an interrupted command is reconciled on the next open. Each command
rewrites the table files it touched in full, which is simple and safe but grows with
history — a correctness-over-scale trade at the current size.

Never edit these files by hand. See
[`architecture/JOURNAL_AND_RECOVERY.md`](architecture/JOURNAL_AND_RECOVERY.md).

## Repository profile

A profile pins the engineering contract for one target repository:
label, canonical path, HEAD at approval, test commands, timeout and review risk.

```bash
./tools/make_profile.py --identity myapp --path /path/to/myapp > myapp.json
./bin/shipwright repo add myapp /path/to/myapp myapp.json
./bin/shipwright repo show myapp
./bin/shipwright repo refresh myapp      # re-issue at a new HEAD, same identity
```

Registration also pins the repository's Git common-directory identity (path, device,
inode), so replacing the repository at the same path is refused.

## Routes: providers and models

Routing lives in a JSON file (`SHIPWRIGHT_ROUTES`). The shipped example,
[`../config/routes.example.json`](../config/routes.example.json), has **every route
disabled** and a placeholder account; it loads through the real validator, and a test
keeps it that way. Nothing in it authenticates anything.

`factory/shipwright_routes.json` is the built-in default used when `SHIPWRIGHT_ROUTES` is
unset. It declares the two shipped adapters as enabled, and **both refuse at preflight**
(`unsupported-interface` for Command Code, `unavailable` for Codex), so it cannot dispatch.
That is a refusal, not a working route.

A route is only usable when its adapter can establish, for the exact account, connector
and model: identity, authentication mechanism, supported entitlement interface, included
allowance, usage windows, purchased-credit status, and that no metered overage or silent
fallback can be incurred. Where billing is unknown, it stays unknown and dispatch is
refused.

**A harness does not establish billing eligibility, and an OAuth login does not prove
included-only entitlement.** See [`limitations/PROVIDER_BILLING.md`](limitations/PROVIDER_BILLING.md).

## Harness configuration

Pi is the default harness. Shipwright locates it via `SHIPWRIGHT_PI_BIN`, then `pi` on
`PATH`. Managed roles are launched with `--no-tools --no-mcp --no-approve --no-extensions`
plus only the approved provider extension, so the agent has **no tool loop** during a
managed attempt. The harness process and that extension still run as your user, outside the
candidate-test sandbox — see
[`limitations/SECURITY_LIMITATIONS.md`](limitations/SECURITY_LIMITATIONS.md).

## What is deliberately not configurable

- The approval authority, the delivery gate, the scheduler and the journal are singular.
  There is no option to add a second one.
- A model response cannot authorise shell execution, approve a plan, bypass tests or
  approve delivery. There is no setting that changes this.
- Containment cannot be disabled to make verification "work" on an unsupported platform.
