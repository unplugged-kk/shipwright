# Workers

A worker is one attempt at one role: Scout, Planner, Ship or Reviewer. It is launched by
the control plane, owned by the control plane, and publishes only through the control
plane.

## Launch

```mermaid
sequenceDiagram
  participant S as scheduler
  participant W as worker
  participant H as harness (Pi)
  participant C as child process
  S->>W: reserve (role, scope, attempt, budget)
  W->>W: check custody, claim session id (exclusive, before spawn)
  W->>H: build argv, fixed tool policy, child environment
  H->>C: spawn in its own session, capture stdout/stderr
  C-->>W: JSONL stream
  W->>W: parse, validate lifecycle, bind report to the settling run
  W-->>S: typed result (or refusal)
```

## Result binding

A managed result is published only from a complete, supported terminal sequence:

- the **first** record is a v3 session header whose id is the launched session id and
  whose cwd is the worktree;
- **no later** session header appears (a change mid-stream is rejected);
- the run reaches `agent_settled` with `aborted: false`, after its final `agent_end`;
- report text comes from the final assistant message of the run that settled, so text
  from an earlier run in the same capture can never be published;
- an empty terminal message is not "no report yet" — it invalidates the run.

Usage is published only for a supported, settled run with a clean exit. A stream that
merely exits zero, or stops at `agent_end`, publishes nothing.

## Single-use session identity

The session id is claimed with an exclusive hard link **before** the spawn. Reusing a
recorded session is refused without starting a process, so two attempts cannot share one
capture.

## Quiescence

A zero exit code is not proof of quiescence. After exit the worker checks process identity
and its recorded session descendants. If that cannot be established — an unreadable
`/proc` entry, an incomplete scan — the run is **not** quiescent: custody is recorded
before the worker releases its locks, and no result is published.

## Cancellation

Cancellation is owner-scoped and journaled through distinct states
(`CANCEL_REQUESTED`, `TERMINATION_ATTEMPTED`, `CANCELLED_BEFORE_LAUNCH`, `CANCELLED`,
`CANCEL_UNCONFIRMED`, `RECOVERY_REQUIRED`). Someone else's worker is never signalled, and
the journal PID is never trusted as proof of what to kill.

## Known limits

- Pi and its configured extensions run as your user; they are not inside the candidate-test
  sandbox.
- A descendant that both leaves the session and reparents before observation is not
  attributable by an ordinary scan. This is why custody exists and why an
  owner-controlled cgroup is required before unattended rollout.
