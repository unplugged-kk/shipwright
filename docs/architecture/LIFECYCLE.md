# Managed task lifecycle

A managed mandate moves through an explicit state machine. States are recorded in the
journal; the projection is rebuilt by replay.

```mermaid
stateDiagram-v2
  [*] --> CREATED
  CREATED --> BLOCKED: scope/plan incomplete
  CREATED --> REVIEW_PENDING: plan approved
  BLOCKED --> RETRY_PENDING: retry-blocked
  RETRY_PENDING --> REVIEW_PENDING
  REVIEW_PENDING --> RUNNING: reserved
  RUNNING --> REVIEW_PENDING: attempt failed
  RUNNING --> REVIEWING: reviewer reserved
  REVIEWING --> REVIEW_PENDING: changes requested
  REVIEWING --> DELIVERY_READY: approved at exact SHA
  REVIEWING --> STALE: commit moved
  DELIVERY_READY --> COMPLETED: delivery approved
  DELIVERY_READY --> STALE: commit moved
  REVIEWING --> RECOVERY_REQUIRED: unproven stop
  RUNNING --> RECOVERY_REQUIRED: unproven stop
  RUNNING --> CANCEL_REQUESTED: cancel
  CANCEL_REQUESTED --> CANCELLED
  CANCEL_REQUESTED --> RECOVERY_REQUIRED
  RECOVERY_REQUIRED --> RETRY_PENDING: confirm-stopped --retry
  RECOVERY_REQUIRED --> CANCELLED: confirm-stopped
```

The diagram mirrors the transition table in `factory/shipwright_flow.py`. Every state
shown (`RETRY_PENDING`, `STALE`, `FAILED`, `DISPATCHED`, `CANCEL_REQUESTED`) exists in
that table; if the code and this diagram disagree, the code is authoritative.

## Gates in order

| # | Gate | Passes when | Fails closed as |
|---|---|---|---|
| 1 | Scope | every changed path is inside the approved scope | task `FAILED`, no state advance |
| 2 | Plan | operator approves the exact plan digest | stays `CREATED`/`BLOCKED` |
| 3 | Attempt budget | attempts remain | `BLOCKED` with the budget reason |
| 4 | Tests | operator authorises the exact commit; sandbox verified | `REVIEW_PENDING`, review attempt not consumed |
| 5 | Review | independent route approves that commit | `REVIEW_PENDING` with the verdict |
| 6 | Delivery | exact SHA still matches reviewed SHA; gate re-verifies | `STALE` or a typed refusal |

```mermaid
flowchart LR
  P[plan digest] -->|human approve| A1{scope + budget}
  A1 -->|ok| W[worker attempt]
  W -->|diff in scope| T{exact commit}
  T -->|human authorize| V[sandboxed verification]
  V -->|evidence| RV{independent review}
  RV -->|approve exact SHA| D{delivery gate}
  D -->|human approve same SHA| C[COMPLETED]
```

## Invariants

- A task cannot be dispatched while any repository custody hold is in force.
- A review verdict is bound to the commit it reviewed; a moved commit invalidates it.
- A refusal during a dependency check blocks only that task; independent tasks continue.
- Cancellation never reports `CANCELLED_BEFORE_LAUNCH` after a candidate process started.
