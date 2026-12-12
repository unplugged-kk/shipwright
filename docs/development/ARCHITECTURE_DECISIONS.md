# Architecture decisions

Significant decisions are recorded as short ADRs under
[`../architecture/ADR/`](../architecture/ADR/), so the reasoning survives the people who had
it.

| ADR | Decision |
|---|---|
| [0001](../architecture/ADR/0001-single-authority.md) | one journal, one scheduler, one approval authority, one delivery gate |
| [0002](../architecture/ADR/0002-fail-closed-boundaries.md) | boundaries fail closed; no silent downgrade |
| [0003](../architecture/ADR/0003-harness-not-authority.md) | a harness is never an approval authority |

## When to write one

Write an ADR when a change is hard to reverse, constrains future work, or would otherwise be
re-litigated. Examples: changing a state transition, adding a module boundary, deciding a
security posture, choosing to support (or refuse) a platform.

Do not write one for ordinary refactors or bug fixes.

## Format

```markdown
# ADR NNNN — short title
* Status: proposed | accepted | superseded by ADR-NNNN
## Context
## Decision
## Rationale
## Consequences
```

Accepted ADRs are not edited to match later code; a later ADR supersedes them and both stay
in the tree.
