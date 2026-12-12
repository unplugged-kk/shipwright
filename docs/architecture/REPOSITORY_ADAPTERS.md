# Repository adapters

The repository adapter owns everything Git: what a repository is, how a worktree is
allocated, and what "the exact candidate" means.

## Registration

`shipwright repo add <id> <path> <profile.json>` records a versioned profile (generate one
with `tools/make_profile.py`, which observes the repository):

- label and canonical path;
- HEAD at approval time;
- the engineering contract: allowed test commands, timeout, review risk;
- the repository identity pin: the Git **common directory** path, device and inode.

The pin is what makes `refresh` safe. Re-issuing a profile is only allowed for the same
repository at the same path with the same common-directory identity; a different
repository swapped into the path is refused rather than silently accepted.

## Worktrees

Worktrees are allocation units, not a security boundary.

- Allocation happens under the store lock, after the custody check, so a hold created
  concurrently wins.
- A managed worktree records that supervisor authority is required; a direct invocation
  without it is refused.
- Custody markers live in the common directory, so **a hold blocks every worktree** of
  that repository. Two checkouts cannot be used to bypass a hold.

## The factory Git boundary

Every factory Git call goes through one wrapper (`factory/shipwright_security.py`) which:

- refuses environment-supplied Git configuration (`GIT_DIR`, `GIT_COMMON_DIR`,
  `GIT_CONFIG`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_KEY_*`, `GIT_CONFIG_VALUE_*`);
- runs with a captured allowlist environment and disables system/global config;
- refuses `include` and `includeIf` (they can import a filter from a file that was not
  enumerated);
- enumerates every content-filter driver and neutralises `clean`, `smudge`, `process` and
  `required` for each, including dotted and multiple-dot driver names;
- re-reads the effective configuration immediately before the operation and refuses if it
  changed;
- converts a refusal into a typed error so settlement records
  `git_configuration_refused` rather than a traceback.

This is a **fail-closed** boundary, not an immutable snapshot: stock Git re-reads
configuration in each process, so a same-user writer racing within the gap is outside the
threat model. That limit is stated rather than glossed.

## Supported operations

Add, checkout, commit, diff, rev-parse and worktree management. There is no automatic
push, merge, pull-request creation or deployment. PR preparation and PR recording verify
what a human created; they never write to a forge.
