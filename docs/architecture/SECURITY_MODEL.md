# Security model

## Trusted computing base

Trusted: the local machine, the local user account, the local store and the operator.
Untrusted: the candidate change, the model's output, and anything a candidate test tries
to do.

The threat addressed is **a candidate escaping verification, review or custody** — not a
compromised host. If the store is writable by an adversary, the evidence trail is not
defensible; it is not signed.

## Boundaries and their guarantees

| Boundary | Guarantee | Not a guarantee |
|---|---|---|
| Bubblewrap verification | candidate tests cannot see the host home, network or writable inputs | containment of the agent worker |
| Materialised inputs | a host checkout change after capture cannot alter what the command reads | atomicity against a same-user race |
| Git boundary | environment/includes refused, filters neutralised, change detected and refused | immutability against a racing writer |
| Custody | an unproven stop blocks every entry point until evidenced release | proof that a detached descendant is gone |
| Approval gates | a model cannot approve a plan, tests or delivery | human infallibility |
| Reviewer independence | a separate attempt from the author must approve the exact SHA (route separation is configuration, not enforced) | correctness of the review |
| Journal | append-only, replayed, refusals recorded | tamper-evidence against the local operator |

## Attack paths considered

| Path | Mitigation |
|---|---|
| Candidate writes a Git filter/hook that executes on `git add` | filters neutralised, hooks/fsmonitor/external diff disabled, includes refused |
| Candidate poisons config via environment | `GIT_*` config and `GIT_DIR` refused outright |
| Candidate hides a filter behind `includeIf` | includes refused |
| Candidate escapes test sandbox | no network, no host home, read-only inputs, PID namespace |
| Test reads a previous command's artifact | private scratch per command, fresh snapshot |
| Worker publishes a forged result | session header, single-use claim, settled terminal record, report bound to that run |
| Worker survives cancellation | conservative quiescence, custody hold, evidenced release |
| Reviewer approves its own work | author/reviewer route separation enforced |
| Commit moves after review | exact-SHA binding, `STALE` on mismatch |
| Unbounded recursion into a second authority | one journal, one scheduler, one approval, one delivery gate |

## Explicit limitations

Read [`../limitations/SECURITY_LIMITATIONS.md`](../limitations/SECURITY_LIMITATIONS.md).
The short version: no resource quotas, no macOS/Windows containment, no detached-descendant
attribution, unsigned local evidence, and the agent worker is not sandboxed.
