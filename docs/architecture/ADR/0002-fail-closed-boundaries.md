# ADR 0002 — boundaries fail closed, never degrade silently

* Status: accepted

## Decision

When containment, evidence, custody or an effective Git configuration cannot be
established, Shipwright refuses the operation. There is no "continue anyway" flag for
managed work.

## Rationale

An agent factory's value is that its output can be trusted. A silent downgrade — running
tests unsandboxed because `bwrap` is missing, or proceeding with unvalidated Git
configuration because enumeration failed — converts a detectable gap into an undetectable
one, attached to evidence that looks complete.

## Consequences

- macOS and Windows refuse managed verification rather than pretending it is contained.
- A Git refusal becomes a typed failure that settles the task; it is never retried through
  an unprotected path.
- Operators get a refusal with a reason, and the documentation states the limitation
  plainly instead of hiding it behind a success path.
