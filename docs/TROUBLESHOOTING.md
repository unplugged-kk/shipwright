# Troubleshooting

## `doctor` says Bubblewrap is missing

Candidate-test containment needs `bwrap`. Without it, managed verification refuses rather
than running tests unsandboxed. Install it:

```bash
sudo apt-get install -y bubblewrap     # Debian/Ubuntu
sudo dnf install -y bubblewrap         # Fedora
```

There is no supported way to disable containment for managed verification.

## "required OS containment is unavailable"

You passed `--require-containment` on a host with no qualified containment backend, or
the platform is macOS/Windows. That is the intended refusal. Run on Linux with Bubblewrap.

## "custody is held"

An earlier execution could not be proven stopped. Every entry point — propose, reserve,
allocate, direct worker launch, retry, verification, delivery — refuses until it is
released with evidence.

1. Inspect: `shipwright worker show <worker-id>` and `shipwright supervisor status`.
2. Verify on the host that no process from that attempt is alive. Do not trust the
   recorded PID alone; compare process start time, session and group.
3. Write down what you checked, then release:

```bash
shipwright supervisor confirm-stopped <task> <worker-id> --evidence ./inspection.txt
```

The artifact must be a regular file of at least 32 bytes; it is retained, its SHA-256 is
recorded, and the release is marked operator-attested. A wrong or unreadable artifact
leaves the hold in place.

## "Git configuration could not be validated"

The factory Git boundary refuses to run when it cannot establish a trustworthy effective
configuration: environment-supplied Git configuration (`GIT_DIR`, `GIT_CONFIG*`), an
`include`/`includeIf` in configuration, a malformed or duplicate filter record, or a
configuration change detected between validation and execution.

- Unset `GIT_DIR` / `GIT_CONFIG*` in the environment you launch from (a Git hook is a
  common cause).
- Remove `include`/`includeIf` from the repository or user Git configuration the factory
  runs against.
- A refusal during delivery verification is typed and recorded as
  `git_configuration_refused`. A refusal during a dependency check moves the dependent
  task to `BLOCKED`; after the boundary is healthy, use
  `shipwright supervisor retry-blocked <task>` (it needs attempts remaining and all
  dependencies `COMPLETED`, and refuses while custody is held).

## A task moved to `BLOCKED` by itself

Read `shipwright task show <id>`; the reason names the refusal. `BLOCKED` is a
task-local, fail-closed outcome — unrelated tasks continue.

## Delivery refused although review passed

The commit moved, or the evidence no longer matches the reviewed SHA. The task becomes
`STALE`. Re-run the attempt so review and delivery bind to the same commit.

## Worker produced no result

Publication requires a complete, supported terminal sequence: the first session header
must match the launched session id and working directory, no later header may appear, and
the run must reach `agent_settled` with `aborted: false`. A stream that merely exits zero,
or stops at `agent_end`, publishes nothing. `shipwright worker show <id>` records the
failure kind.

## Two worktrees of the same repository block each other

Custody is per **Git common directory**, not per checkout. A hold taken through one
worktree blocks every worktree of that repository until released with evidence. This is
intentional: an uncertain process cannot be attributed to a single checkout.

## Tests pass but CI fails

`make check` is offline and broader than a single suite: it also runs the import-boundary
check and the documentation link check. Run `make imports` and `make docs` individually
to see which one failed.
