# Operations guide

Day-to-day running of a Shipwright store. Commands assume `SHIPWRIGHT_STORE` is set.

## Routine checks

```bash
shipwright status                    # one-line counts
shipwright supervisor status         # active workers and custody
shipwright worker list               # per-attempt records with failure kinds
shipwright inbox pending             # durable supervisor notices
shipwright supervisor watch          # wait for the next notice, then exit
```

## Running stages

```bash
shipwright supervisor run <id> --iterations 1   # bounded: never an unbounded loop
```

`run` reserves one eligible stage at a time. It does not merge and does not deliver.
Delivery is a separate, explicit operator action.

## Approvals

| Gate | Command | What is being approved |
|---|---|---|
| Plan | `shipwright mandate approve-plan <id>` | the exact plan digest and scope |
| Tests | `shipwright supervisor authorize-tests <task> <commit>` | running the candidate's tests at that commit |
| Review | (Reviewer attempt) | the exact commit, by an independent route |
| Delivery | `shipwright supervisor approve-delivery <task> <sha>` | delivering that exact commit |

Approval binds to a digest or SHA. If the commit moves after review, delivery is refused
and the task becomes `STALE`.

## Cancellation and custody

```bash
shipwright supervisor cancel demo.1
```

Cancellation is owner-scoped and conservative. The journal distinguishes
`CANCEL_REQUESTED`, `TERMINATION_ATTEMPTED`, `CANCELLED_BEFORE_LAUNCH`, `CANCELLED`,
`CANCEL_UNCONFIRMED` and `RECOVERY_REQUIRED`.

If termination cannot be proven, a **custody hold** is recorded and further dispatch for
that repository is refused — at every entry point, not just the scheduler. Release needs
evidence:

```bash
shipwright supervisor confirm-stopped demo.1 <worker-id> --evidence ./inspection.txt
```

This retains the artifact, records its digest and your label, and releases the hold as
operator-attested. A repeated confirmation is idempotent.

## Recovery

```bash
shipwright supervisor recover
```

Replay reconciles interrupted states conservatively. A crash between the journal commit
and the marker write leaves a journal hold that still gates dispatch; an interrupted
write that left only a marker is reconciled into the journal before release.

## Evidence

Evidence lives under the store. A delivered task's evidence includes the candidate input
digest, the materialised snapshot digest, per-command results, the review verdict bound
to the exact commit, and the delivery gate result. Runtime provenance is recorded as
`host-mounts-not-fingerprinted`: source integrity is attested, host toolchain
reproducibility is not.

## What an operator must not do

- Do not edit `tasks.tsv`, `gates.tsv` or `events.tsv` by hand. The journal is
  authoritative and replay will overwrite a hand-edited projection.
- Do not delete a custody marker to "unblock" a repository. Release it with evidence, so
  the decision is recorded.
- Do not treat a green test run as a delivery. Delivery needs approval and a gate result.
