# CLI reference

`shipwright [--store DIR] [--require-containment] <command> ...`

`--require-containment` (a **global** flag, so it must precede the subcommand) is a hard,
**unconditional** gate: every invocation refuses. No containment adapter is declared
"qualified" in the registry sense, so the flag can never succeed by design. It exists so a
CI job or shared machine can guarantee that the process will not execute anything:

```bash
shipwright --require-containment supervisor run demo.1   # always refuses, by design
```

Candidate-test containment is a different mechanism: verification uses Bubblewrap on Linux
and refuses when it is unavailable. See
[`architecture/EXECUTION_BACKENDS.md`](architecture/EXECUTION_BACKENDS.md).

## Commands

### `doctor`
Environment and platform capability report as JSON. No network, no model calls, and **no
side effects** (it does not create the store). Exit 1 if a required check fails.

### `init`
Create an empty store at `--store` / `SHIPWRIGHT_STORE` / `./.shipwright`.

### Manual tracker: `task`, `approve`, `reject`, `report`, `status`

These belong to the **manual tracker** that predates the managed lifecycle. They still work
and keep their exit codes, but each prints a one-time deprecation notice naming the managed
replacement. New work should use `mandate` + `supervisor`; use `worker`, `metrics`, `costs`
and `trace` for inspection.

| Command | Managed replacement named by the notice |
|---|---|
| `task` | `plan`, `worker` |
| `approve` | `plan approve`, `deliver approve` |
| `reject` | `run cancel` |
| `report` | `inspect status`, `inspect metrics` |
| `status` | `inspect status` |

`SHIPWRIGHT_NO_DEPRECATION=1` (or `0`/`false`/empty to keep them on) silences the notices.
The supported inspection commands are `worker list`/`show`, `metrics`, `costs` and `trace`.

### `report` / `status`
`report` prints an observability-style summary from the local store; `status` prints
one-line counts.

### `repo`
| Subcommand | Purpose |
|---|---|
| `add <id> <path> <profile.json>` | register a repository with a versioned profile |
| `refresh <id> <profile.json>` | re-issue the profile at the current HEAD (same identity) |
| `list` / `show <label>` | inspect registrations |

### `mandate`
| Subcommand | Purpose |
|---|---|
| `create <id> <repository> <plan.json>` | record a managed mandate from a plan document |
| `propose <id> <repository> <objective> --allow-model-calls` | run Scout and Planner to draft a plan |
| `show <id>` | mandate detail, including the plan digest |
| `approve-plan <id> <plan_sha>` | human approval bound to that exact digest |

The plan document names each task's `scope` (the only paths it may change), `tests`,
`max_attempts` and `timeout`. Model calls always require an explicit `--allow-model-calls`.

### `supervisor`
`status`, `run <id> [--iterations N] [--allow-model-calls]`, `recover`, `brief`, `progress`, `wait-open`,
`wait-resolve`, `wait-transfer`, `reconcile`, `watch`, `cancel`, `retry-blocked`,
`confirm-stopped --evidence FILE`, `authorize-tests`, `approve-delivery`,
`delivery-status`, `prepare-pr`, `monitor-pr`, `record-pr`.

`prepare-pr`, `monitor-pr` and `record-pr` prepare and verify a pull request that a human
creates. Shipwright never pushes or merges.

### `worker`
`list` / `show <id>` — per-attempt launch records, exit codes, quiescence and failure
kinds.

### `inbox`
`emit`, `pending`, `ack` — durable supervisor handoff notices as JSON.

### `metrics`, `costs`, `trace`
Derived reporting from the local store. `trace <task>` exports one task as local
OTLP/JSON: correlation inside this store, not a complete execution timeline.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | success |
| 1 | refused: invalid state, failed gate, custody held, missing evidence, unsupported platform |
| 2 | usage error (argparse) |

A refusal never advances state and never prints a success line.
