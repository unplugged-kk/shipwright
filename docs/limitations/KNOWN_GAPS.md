# Known gaps

Concrete, current gaps with no pretence that they are solved.

## Verification

| Gap | Impact | Workaround |
|---|---|---|
| No CPU/memory/PID/disk quotas | a runaway candidate can exhaust the host | run on a disposable VM; provision cgroups externally |
| Inputs copied, not atomically snapshotted | same-user race during copy is out of scope | run on a machine where you are the only writer |
| Host toolchain not fingerprinted | "same inputs" does not mean "same environment" | pin the runner image |
| Extended attributes and external Git objects not digested | unusual filesystems may hide inputs | keep candidates plain files |

## Process and custody

| Gap | Impact | Workaround |
|---|---|---|
| Agent worker unsandboxed | the harness and provider extension run with your permissions (managed roles launch with tools/MCP/extensions disabled, but that is a launch flag, not an OS boundary) | use a dedicated account or VM |
| Detached descendants unattributable | an escaped process may not be seen | owner-controlled cgroup; reboot the runner |
| Evidence unsigned | a local writer can forge it | protect store permissions |

## Harness and provider

| Gap | Impact | Workaround |
|---|---|---|
| Only Pi is qualified | other harnesses cannot be used yet | use Pi |
| No qualified provider route | model-backed work refuses | supply verified entitlement for your account |

## Platform

| Gap | Impact | Workaround |
|---|---|---|
| macOS/Windows containment unqualified | managed verification refuses | run verification on Linux |
| Only Linux x86_64 tested | other architectures unverified | test before relying on them |

## Product scope

| Gap | Impact |
|---|---|
| No merge, PR creation or deployment | a human performs the final step |
| No dashboard or HTTP API | CLI only |
| `--scope` is literal | large multi-file changes need explicit scope |
| Journal-level trace, not a full timeline | process internals are not exported |

## Non-blocking code follow-ups from the original implementation review

These are recorded honestly rather than silently fixed, because they do not affect safety:

1. Settlement records a fixed refusal string for a Git security refusal; the specific cause
   lives in the exception text and is not appended (bounded) to the journal.
2. The custody-reconciliation release test constructs its marker-only state with a stubbed
   writer; the reconciliation and release paths themselves run unpatched, but the fixture
   setup is simulated rather than produced by a real interrupted write.
3. A parsed review can remain attached to a `REVIEW_PENDING` task after a refused
   settlement. It is not delivery-reachable (delivery requires `DELIVERY_READY`).
4. The operator note about `retry-blocked` does not spell out its preconditions (attempts
   remaining, dependencies `COMPLETED`, no custody hold).
5. The dependency-refusal catch is broader than necessary (`FlowError`); it is correct today
   because delivery verification raises nothing else.

Contributions addressing these are welcome; they need the same test-first standard as any
other change.
