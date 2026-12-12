# Control plane

The control plane is the only authority in Shipwright. It is one process family sharing
one store, with one journal, one scheduler, one approval authority and one delivery gate.
There is no configuration that adds a second of any of these.

## Store and transactions

All state lives in the store directory. `events.tsv` is an append-only journal and the
source of truth; `tasks.tsv` and `gates.tsv` are projections rebuilt by replay.

Every command runs inside a store transaction that takes a single store-wide lock — reads
included, so a reader never observes a half-applied transition across tables. Output is
buffered until the commit succeeds, so a failed commit never prints the success line an
operator would otherwise believe.

```mermaid
sequenceDiagram
  participant CLI
  participant Lock as store lock
  participant J as events.tsv
  participant T as projections
  CLI->>Lock: acquire (exclusive, or shared for reads)
  CLI->>J: replay to current state
  CLI->>J: append transition(s)
  J-->>CLI: commit (fsync + rename)
  CLI->>T: rebuild projection
  CLI->>Lock: release
  CLI-->>CLI: print buffered output
```

## Authorities

| Authority | Holder | Cannot be delegated to |
|---|---|---|
| Plan approval | operator, by plan digest | a model, a worker, a harness |
| Test authorisation | operator, by exact commit | the worker that wrote the code |
| Review verdict | independent Reviewer route | the author route |
| Delivery | operator, by exact SHA, after the gate | the scheduler or a harness |

The Reviewer must use a different provider route from the author. That is enforced, not
advisory.

## Fail-closed contract

Every control-plane refusal follows the same shape: nothing advances, no success line is
printed, and the reason is recorded or returned as a typed error. Refusals are ordinary
outcomes, not exceptions to be swallowed.

## Why singular

Two schedulers would need a shared reservation protocol, and two journals would need
reconciliation — both are ways to lose the property that one place decides what may run.
The project declines that complexity instead.
