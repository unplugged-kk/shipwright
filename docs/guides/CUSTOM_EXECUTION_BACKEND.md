# Writing an execution backend

> **Status: design.** Only one backend exists (Linux Bubblewrap, hardcoded in
> `factory/shipwright_security.py`). There is no backend registry and no capability
> declaration; adding a backend today means changing that module. The interface below is
> the shape a future backend should take.

An execution backend provides the OS boundary for candidate code. This guide describes the
interface and the guarantees you must declare.

## Guarantees to declare

| Guarantee | Meaning |
|---|---|
| `readonly_inputs` | the candidate tree cannot be modified by the command |
| `isolated_home` | the command cannot read or write the host home |
| `network_denied` | no outbound network |
| `pid_isolation` | processes die with the runner |
| `resource_limits` | CPU/memory/PID/disk caps are actually enforced |
| `quiescence_evidence` | the backend can prove the run's processes are gone |

The control plane must refuse a workflow whose required guarantee is not declared and
enforced. Declaring a guarantee you do not enforce is worse than declaring none.

## Reference: Bubblewrap

`factory/shipwright_security.py` is the implemented backend. Note what it does beyond
"wrap the command": it materialises the checkout and Git metadata, mounts them read-only,
gives each command a private `HOME`/`TMPDIR`, denies network, and refuses when `bwrap` is
absent. Copy that shape rather than inventing a different one.

## Do not

- Do not add a fallback that runs verification uncontained when the backend is missing.
- Do not claim resource limits from configuration; verify actual placement and effective
  limits by observation.
- Do not treat a worktree as isolation.
- Do not declare macOS or Windows support without native tests — the project refuses those
  platforms for managed verification today.

## Testing

Adapt `factory/test-shipwright-sandbox.py`: host modification after capture, ignored-file
reads, Git metadata mutation, symlink change, write attempts into inputs, private-scratch
isolation, and refusal when the backend is unavailable. A backend that cannot pass those is
not ready to be the default.
