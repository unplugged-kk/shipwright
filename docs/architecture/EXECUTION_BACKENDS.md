# Execution backends

An execution backend provides the OS-level boundary for candidate code: process, files,
network and (where implemented) resource limits. It is separate from the harness, which
runs the *agent*, not the *candidate*.

## Status

| Backend | State |
|---|---|
| Linux **Bubblewrap** | Implemented and qualified on the tested Linux host (candidate-test containment) |
| Delegated cgroup resource limits | **Not implemented** — external host prerequisite |
| Container-backed execution | Planned; not implemented |
| Remote isolated workers | Planned; not implemented |
| Native macOS sandbox | **Not qualified** |
| Windows | **Unsupported** |

Nothing in this table may be advertised as supported until it has an implementation and
passes its tests.

## Current Bubblewrap backend

`factory/shipwright_security.py` builds the sandbox:

- no network, no host home, private `HOME`/`TMPDIR` per command;
- **materialised copies** of the candidate checkout and Git metadata, mounted read-only,
  so a host-side change after capture cannot alter what the command reads;
- Git metadata and `.git` read-only; the candidate worktree read-only for verification;
- a PID namespace that dies with the runner;
- only the runtime directories the toolchain needs are mounted, from an explicit list.

If Bubblewrap is unavailable, managed verification **refuses**. There is no "run it
unsandboxed" switch for managed evidence.

## Containment versus isolation

```mermaid
flowchart LR
  subgraph host["your user session (trusted)"]
    P["Pi harness + extensions<br/>(NOT sandboxed)"]
    subgraph bwrap["bubblewrap (candidate tests only)"]
      T["candidate test process"]
    end
  end
  P -->|"builds + runs commands through"| bwrap
```

- A **git worktree is not a security boundary**.
- Containing candidate tests is **not** containing the agent worker.
- The sandbox enforces no CPU, memory, PID or disk quotas.

## Resource limits

Unbounded CPU, memory, PIDs and disk are a real limitation: a runaway candidate can
exhaust the host. Enforcement requires an owner-provisioned, delegated cgroup subtree
plus a storage quota, verified by observing actual placement and effective limits — not by
reading configuration files. Until that exists, Shipwright reports no quota and claims
none.

## Adding a backend

See [`../guides/CUSTOM_EXECUTION_BACKEND.md`](../guides/CUSTOM_EXECUTION_BACKEND.md). A
backend must declare which guarantees it provides (isolation, read-only inputs, network
denial, resource limits, quiescence) and the control plane must refuse a workflow whose
required guarantee is missing.
