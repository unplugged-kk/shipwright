# ADR 0003 — a harness is never an authority

* Status: accepted

## Decision

The agent harness may propose, edit and report. It may not approve a plan, authorise
tests, approve delivery, or write to the journal.

## Rationale

The harness is the component most exposed to model output. If it held any approval
authority, a prompt — or a candidate file that influences a prompt — could become an
approval. Keeping the harness behind an authority boundary means the worst a compromised
harness can do is produce a refused result.

## Consequences

- Approval paths are deterministic or operator-driven.
- Reviewer independence (a different provider route) is enforceable.
- A harness cannot "helpfully" retry through an unapproved tool policy or provider.
