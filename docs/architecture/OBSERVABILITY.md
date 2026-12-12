# Observability

Observability is derived from the journal. There is no second event store and no external
telemetry authority.

## Commands

| Command | What it reports |
|---|---|
| `shipwright status` | one-line counts by state |
| `shipwright report` | observability-style summary from the local store |
| `shipwright worker list` / `show` | per-attempt launch record, exit, quiescence, failure kind |
| `shipwright metrics` | derived counters |
| `shipwright costs` | usage records by provider/role, where usage was reported |
| `shipwright trace <task> --format json` | one task as local OTLP/JSON |
| `shipwright supervisor progress` | report-only progress for the current attempt |

## Milestones

The projection derives milestones from journal events: plan created and approved, tests
authorised and launched, review settled, custody held and released, cancellation stages,
delivery. Attempt-level termination events are deduplicated so a repeated worker record
does not repeat a milestone.

PR health is stored separately from task state: a health observation can never rewrite
the lifecycle state of a task.

## What this is and is not

- It **is** local correlation: stable task identity plus attempt and stage ids.
- It is **not** a complete execution timeline: process internals and harness arguments are
  deliberately not exported.
- It is **not** an external metrics service, and it does not transmit anything anywhere.

## Progress is report-only

`PROGRESS_OBSERVED`, `POSSIBLE_STALL` and `PROGRESS_UNKNOWN` carry **no** signal or retry
authority. A stall is an observation for a human, not a reason for the factory to kill or
retry anything.
