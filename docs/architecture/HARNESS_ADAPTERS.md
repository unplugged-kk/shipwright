# Harness adapters

An **agent harness** runs one model session for one role and reports a structured
result. It is not the control plane, not the provider, and not the execution backend.

## Status

| Harness | State |
|---|---|
| **Pi** | Default adapter, implemented and qualified |
| Claude Code, Codex CLI, OpenCode, Cursor Agent, others | **Extension point only — no adapter exists, nothing is qualified** |

There is no compatibility shim that pretends an unimplemented harness works. An
unqualified harness is a refusal, not a degraded run.

## Contract (proposed design — not implemented)

> **Status: design.** There is no adapter registry and no capability declaration in the
> code today. The harness layer is two functions in `factory/shipwright_harness.py`, called
> directly by `factory/shipwright_worker.py`. Adding a harness today means **modifying the
> worker**, not registering an adapter. This section describes the contract a future adapter
> should implement; treat it as a design target, not an extension point that exists.

The intended contract: every adapter must declare what it can actually do and refuse what it
cannot.

| Area | Requirement |
|---|---|
| Identity | harness name, version, binary path and how it was discovered |
| Discovery | available models, roles and capabilities |
| Authentication | mechanism and account identity — never the secret itself |
| Session | create, resume, inspect, terminate; a stable session identity |
| Input | explicit prompt, role instructions, scoped context |
| Tools | an explicit, enforceable tool policy per role |
| Execution | launch argv, working directory, process ownership, child environment |
| Output | structured result plus the stream/protocol version it was parsed from |
| Progress | recognised progress events with provenance |
| Completion | an exact terminal record and exit state |
| Cancellation | owner-controlled termination plus quiescence evidence |
| Usage | provider-attributed usage when available, otherwise explicitly unknown |
| Errors | typed launch, authentication, protocol and execution failures |

Capability declaration is mandatory. A workflow that requires a capability the adapter
does not declare must fail before spawning.

## What an adapter may not do

- Approve a plan, authorise tests, or approve delivery.
- Write to the journal directly.
- Signal processes it did not start.
- Report a result it cannot bind to a completed session.
- Claim usage or billing the provider did not attest.

## Building one

See [`../guides/CUSTOM_HARNESS.md`](../guides/CUSTOM_HARNESS.md). The conformance bar is
the same suite the Pi adapter passes: session identity, tool policy enforcement, launch
and process ownership, output protocol, cancellation and recovery, refusal behaviour, and
an independent integration review.

## Current Pi adapter

`factory/shipwright_harness.py` builds argv explicitly, fixes the tool policy per role,
constructs a minimal child environment (dropping provider keys it must not leak), and
locates the binary via `SHIPWRIGHT_PI_BIN` or `pi` on `PATH`. Capture parsing lives in
`factory/shipwright_worker.py` and validates the session header, lifecycle and terminal
record before anything is published.
