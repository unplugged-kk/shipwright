# Platform support

Labels used across this project:

| Label | Meaning |
|---|---|
| **Implemented** | the code exists and runs |
| **Tested** | covered by the offline suite in this repository |
| **Qualified** | tested on the environment named, with containment or isolation actually verified |
| **Experimental** | usable, but may change or be incomplete |
| **Unsupported** | not implemented; expected to fail or refuse |
| **Planned** | a design target, not present |

## Capability matrix

| Capability | Status | Notes |
|---|---|---|
| Control-plane CLI | **Implemented, tested** | `factory/shipwright` |
| Managed lifecycle, plan approval, attempt budget | **Implemented, tested** | scheduler + journal suites |
| Exact-commit test authorisation | **Implemented, tested** | refuses a moved commit |
| Independent review with exact-SHA binding | **Implemented, tested** | author/reviewer route separation enforced |
| Exact-SHA delivery approval | **Implemented, tested** | gate re-verifies at delivery |
| Journal, replay, recovery | **Implemented, tested** | limitations below |
| Custody and evidenced release | **Implemented, tested** | per Git common directory |
| Pi harness | **Default adapter, implemented and qualified** | `factory/shipwright_harness.py` |
| Other harnesses | **Unsupported** (interface documented) | no adapter exists |
| Provider-neutral routing | **Implemented, tested** | offline fixtures |
| Command Code entitlement | **Unsupported interface** — blocked | adapter reports `unsupported-interface` |
| Codex included-only billing | **Not qualified** — blocked | entitlement `unavailable` |
| Linux Bubblewrap verification | **Implemented, qualified on the tested Linux host** | no network, no host home, read-only inputs |
| Delegated cgroup resource limits | **Not verified** | external host prerequisite |
| CPU / memory / PID / disk quotas | **Unsupported** | none enforced |
| Detached-descendant containment | **Residual limitation** | not attributable by process scans |
| macOS candidate containment | **Unsupported** — refuses | no qualified backend |
| Windows execution | **Unsupported** | — |
| Remote workers | **Planned** | not implemented |
| Distributed scheduler | **Planned** | will not be added to this authority (see ADR 0001) |
| Automatic PR creation | **Unsupported** | PR prep/verify only; humans push |
| Automatic merge / deployment | **Unsupported** | by design |
| Dashboard / HTTP API | **Not planned for 0.1** | CLI product |

## Platform matrix

| Platform | CLI + journal | Managed verification (containment) |
|---|---|---|
| Linux (tested: Ubuntu, x86_64) | Tested | **Qualified with Bubblewrap** |
| Linux (other distributions) | Expected to work | Expected, unverified |
| macOS | Expected to work | **Refuses** (no qualified backend) |
| Windows | Unsupported | Unsupported |

"Expected to work" means the code paths are portable and CI covers the logic, but the exact
platform has not been qualified.

## Quality checks

| Check | Tool |
|---|---|
| Offline suites | `make test` |
| Containment (Linux + Bubblewrap) | `make sandbox` |
| Journal fault injection | `make journal-faults` |
| Mutation coverage (8 injected defects) | `make mutations` |
| Import boundaries | `make imports` |
| Documentation links | `make docs` |
| CI | `.github/workflows/ci.yml` |
