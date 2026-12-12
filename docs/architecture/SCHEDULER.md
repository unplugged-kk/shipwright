# Scheduler

The scheduler is a bounded, single-pass reserve loop. It is not a daemon: `supervisor run`
reserves the stages of one mandate and returns (`--iterations N` bounds how many passes
it makes; there is no unbounded loop and no daemon).

## Reservation order

```mermaid
flowchart TB
  A[scan eligible tasks] --> B{custody held for repo?}
  B -->|yes| X[refuse / skip]
  B -->|no| C{dependencies COMPLETED and verified?}
  C -->|refused| BL[BLOCKED, task-local, continue scan]
  C -->|stale dep| ST[dep -> STALE]
  C -->|ok| D{role + concurrency cap}
  D -->|full| X
  D -->|ok| E[reserve worker row]
  E --> F[allocate worktree under store lock]
  F --> G[launch, fenced by the same lock as cancel]
```

## Properties

- **Bounded**: no unbounded loop, no background daemon, no polling thread.
- **Task-local failures**: a refusal for one task does not stop the scan; independent
  eligible tasks are still considered.
- **Custody-gated**: reservation, allocation and launch all re-check the canonical hold.
- **Race-safe allocation**: the store lock is held across the custody check and worktree
  creation, so a hold created concurrently wins.
- **Cancellation-fenced**: the same store transaction spans the decision and the actual
  `Popen`, so cancellation either prevents the spawn or follows the running policy.

## Concurrency

A per-role cap limits how many attempts run at once. The cap is checked before the
dependency loop, so a saturated role does not consume eligible tasks.

## Retry

A retry needs remaining attempts, all dependencies `COMPLETED`, and no custody hold:

```bash
shipwright supervisor retry-blocked <task>
```

`RETRY_PENDING` briefs are bounded: an oversized continuation brief is a task-local
refusal that preserves the approved scope rather than truncating it.
