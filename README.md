# Shipwright

**An extensible, evidence-driven control plane for bounded agent software work.**

Shipwright coordinates a bounded engineering task from plan to reviewable delivery:
one task journal, one scheduler, one approval authority, one delivery gate. It does
not merge, deploy or ship anything on its own.

```
plan  ->  human approval  ->  worker attempt  ->  sandboxed verification
      ->  independent review  ->  exact-commit approval  ->  delivery candidate
```

Everything in that chain is recorded, and every step is enforced in code rather than
in a prompt.

## Why

Giving an agent a shell and a repository is easy. Trusting the result is not. Shipwright
exists to make agent work **reviewable and verifiable**:

- **Bounded** — one task, an approved file scope, an attempt budget.
- **Approved** — a human approves the plan digest and the exact commit before delivery.
- **Verified** — candidate tests run against a materialised, read-only copy of the
  candidate with a recorded snapshot digest.
- **Independent** — a Reviewer role, running as its own attempt, must approve the exact
  commit under review. Configure it on a separate provider route; route separation is a
  configuration requirement, not an enforced guarantee.
- **Recoverable** — an interrupted or unconfirmed execution retains custody of the
  repository until an operator releases it with evidence.
- **Honest** — a refusal is recorded as a refusal. There is no success-by-fallback.

## What is supported today

| Capability | Status |
|---|---|
| Control-plane CLI (`shipwright`) | **Implemented, tested** |
| Managed task lifecycle, plan approval, attempt budget | **Implemented, tested** |
| Exact-commit test authorisation and delivery approval | **Implemented, tested** |
| Independent Reviewer with exact-SHA verdict binding | **Implemented, tested** |
| Journal, replay and recovery | **Implemented, tested** (limitations documented) |
| Pi agent harness | **Default adapter, implemented and qualified** |
| Other harnesses (Claude Code, Codex CLI, OpenCode, …) | **Not implemented** — no adapter interface exists yet; adding one means changing the worker |
| Provider-neutral routing | **Implemented, tested offline** |
| Linux Bubblewrap candidate-test containment | **Implemented, qualified on the tested Linux host** |
| macOS / Windows candidate containment | **Not qualified / unsupported** |
| CPU, memory, PID, disk quotas | **Not enforced** — external prerequisite |
| cgroup resource delegation | **Not verified** in the source environment |
| Detached-descendant containment | **Residual limitation** |
| Automatic merge, PR creation, deployment | **Not implemented** |

Full details, including what "qualified" means here, are in
[`docs/limitations/PLATFORM_SUPPORT.md`](docs/limitations/PLATFORM_SUPPORT.md).

## Requirements

- **Python 3.11+** (standard library only — Shipwright has **no third-party runtime
  dependencies**)
- **Git 2.31+**
- **Bubblewrap** for candidate-test containment on Linux (strongly recommended; the
  factory refuses to pretend it is contained when Bubblewrap is unavailable)
- **An agent harness**: Pi is the default and only qualified harness
- Linux is the qualified platform for sandboxed verification

See [`docs/INSTALLATION.md`](docs/INSTALLATION.md).

## Quickstart (no model calls, no provider account)

```bash
git clone https://github.com/unplugged-kk/shipwright.git
cd shipwright

./bin/shipwright doctor                     # environment report; no network, no model calls
./bin/shipwright init                       # create the local store
./tools/make_profile.py --identity myapp --path /path/to/your/app > myapp.json
./bin/shipwright repo add myapp /path/to/your/app myapp.json
./bin/shipwright repo list
```

`make_profile.py` observes the repository (static read plus `git rev-parse`) and emits the
profile a registration requires. Profiles are pinned to a commit, so regenerate one with
`repo refresh` when the repository legitimately advances.

You can inspect, plan and validate the factory **without** any provider login or spend.
Model-backed work is a separate, explicitly configured step.

Full walkthrough: [`docs/QUICKSTART.md`](docs/QUICKSTART.md).

## How it works

```
                     ┌──────────────────────── control plane ────────────────────────┐
  shipwright CLI ───► │ journal ─ scheduler ─ approvals ─ custody ─ evidence ─ delivery │
                     └───────┬───────────────┬───────────────┬──────────────┬─────────┘
                             │               │               │              │
                     agent harness     model provider   exec backend   repo adapter
                        (Pi)            (per route)     (bubblewrap)     (git)
```

Seven boundaries stay separate on purpose: the control plane, the agent harness, the
model provider, the execution backend, the repository adapter, the verification
system, and review/delivery. A harness cannot approve its own work; a model response
cannot authorise a shell command, approve a plan, bypass tests or approve delivery.

Start at [`docs/architecture/OVERVIEW.md`](docs/architecture/OVERVIEW.md).

## Security

Shipwright assumes the local machine and the local journal are **trusted**. It defends
against a candidate that tries to escape verification, not against an operator who can
edit the journal. Read [`SECURITY.md`](SECURITY.md) and
[`docs/limitations/SECURITY_LIMITATIONS.md`](docs/limitations/SECURITY_LIMITATIONS.md)
before running model-written code.

Two rules worth stating plainly:

- A git worktree is **not** a security boundary.
- Containment of candidate tests is **not** containment of the agent worker.

## Extending

- Add a harness: [`docs/guides/CUSTOM_HARNESS.md`](docs/guides/CUSTOM_HARNESS.md)
- Add a provider: [`docs/guides/CUSTOM_PROVIDER.md`](docs/guides/CUSTOM_PROVIDER.md)
- Add an execution backend: [`docs/architecture/EXECUTION_BACKENDS.md`](docs/architecture/EXECUTION_BACKENDS.md)

New adapters must pass their conformance suite before being described as supported.
There is no compatibility layer that fakes an integration.

## Project layout

```
bin/shipwright          CLI entry point
factory/                control plane, adapters, tests (stdlib only)
config/                 example configuration (all routes disabled)
docs/                   installation, architecture, guides, limitations
```

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md) and
[`docs/development/TESTING.md`](docs/development/TESTING.md). Tests are offline and
deterministic; they never call a paid model.

## License

Apache-2.0. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).
