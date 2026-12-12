# Managed task lifecycle

A managed mandate moves through an explicit state machine. States are recorded in the
journal; the projection is rebuilt by replay.

```mermaid
stateDiagram-v2
  CREATED --> DISPATCHED
  CREATED --> BLOCKED
  CREATED --> CANCELLED
  DISPATCHED --> RUNNING
  DISPATCHED --> BLOCKED
  DISPATCHED --> FAILED
  DISPATCHED --> RETRY_PENDING
  DISPATCHED --> CANCEL_REQUESTED
  DISPATCHED --> RECOVERY_REQUIRED
  RUNNING --> REVIEW_PENDING
  RUNNING --> BLOCKED
  RUNNING --> FAILED
  RUNNING --> RETRY_PENDING
  RUNNING --> CANCEL_REQUESTED
  RUNNING --> RECOVERY_REQUIRED
  REVIEW_PENDING --> REVIEWING
  REVIEW_PENDING --> BLOCKED
  REVIEW_PENDING --> CANCELLED
  REVIEWING --> FAILED
  REVIEWING --> BLOCKED
  REVIEWING --> RETRY_PENDING
  REVIEWING --> REVIEW_PENDING
  REVIEWING --> DELIVERY_READY
  REVIEWING --> CANCEL_REQUESTED
  REVIEWING --> RECOVERY_REQUIRED
  DELIVERY_READY --> COMPLETED
  DELIVERY_READY --> STALE
  DELIVERY_READY --> CANCELLED
  RETRY_PENDING --> DISPATCHED
  RETRY_PENDING --> BLOCKED
  RETRY_PENDING --> CANCELLED
  CANCEL_REQUESTED --> CANCELLED
  CANCEL_REQUESTED --> RECOVERY_REQUIRED
  RECOVERY_REQUIRED --> CANCELLED
  RECOVERY_REQUIRED --> REVIEW_PENDING
  RECOVERY_REQUIRED --> RETRY_PENDING
  BLOCKED --> RETRY_PENDING
  BLOCKED --> CANCELLED
  COMPLETED --> STALE
  [*] --> CREATED
```

This diagram is generated from `TRANSITIONS` in `factory/shipwright_flow.py` — every edge
above exists in that table, and no edge exists that is not in it. If you change a
transition, update both.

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
