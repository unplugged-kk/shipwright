# CLI reference

`shipwright [--store DIR] [--require-containment] <command> ...`

`--require-containment` refuses to run at all unless an OS containment adapter is
qualified. Use it in CI and on shared machines.

## Commands

### `doctor`
Environment and platform capability report as JSON. No network, no model calls. Exit 1
if a required check fails.

### `init`
Create an empty store at `--store` / `SHIPWRIGHT_STORE` / `./.shipwright`.

### `task`
| Subcommand | Purpose |
|---|---|
| `create <title> [--scope PATH]...` | record a manual task and its allowed file scope |
| `list` | list tasks |
| `show <id>` | one task with state, scope and evidence references |
| `set <id> ...` | adjust an operator-owned field |

### `approve` / `reject`
Resolve a pending gate and advance, or mark the task `FAILED`.

### `report` / `status`
`report` prints an observability-style summary from the local store; `status` prints
one-line counts.

### `repo`
| Subcommand | Purpose |
|---|---|
| `add <label> <path> --profile FILE` | register a repository with a versioned profile |
| `refresh <label> --profile FILE` | re-issue the profile at the current HEAD (same identity) |
| `list` / `show <label>` | inspect registrations |

### `mandate`
| Subcommand | Purpose |
|---|---|
| `create <objective> --repo LABEL --scope PATH...` | start a managed mandate |
| `propose <id>` | run Scout and Planner to draft a plan (uses the route) |
| `show <id>` | mandate detail |
| `approve-plan <id>` | human approval of the exact plan digest |

### `supervisor`
`status`, `run --max-stages N`, `recover`, `brief`, `progress`, `wait-open`,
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
