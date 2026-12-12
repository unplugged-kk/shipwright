# ADR 0001 — one journal, one scheduler, one approval, one delivery gate

* Status: accepted
* Context: earlier iterations of the factory experimented with extra execution and
  reconciliation layers and converged on a single control plane because the duplicated
  layers kept disagreeing about what was authoritative.

## Decision

Shipwright has exactly one journal, one scheduler, one approval authority and one delivery
gate. Adding a second of any of these is out of scope and will be declined.

## Rationale

Two schedulers require a shared reservation protocol; two journals require reconciliation;
two delivery gates require deciding which one is authoritative — under pressure, the wrong
one wins. Each duplicate is a way to lose the single property the project exists to
provide: one place that decides what may run and what may be delivered.

## Consequences

- There is no plugin point for a scheduler, journal or delivery authority.
- Harnesses, providers, execution backends and repository adapters *are* pluggable, because
  they sit behind an authority rather than beside it.
- A feature that would need a second authority is reframed as a change to the existing one.
