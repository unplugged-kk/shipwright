# Repository onboarding

What a repository must satisfy before Shipwright can work on it, and how to prepare it.

## Requirements

- A Git repository with at least one commit on a branch the factory can check out.
- A test command that runs **offline** and non-interactively.
- Tests that do not require network access, credentials, or a database you cannot start
  locally (the sandbox has no network).
- A build that writes into its own directory or `$TMPDIR`, not outside the checkout.

## Write a profile

```json
{
  "label": "notes",
  "test_commands": [["python3", "-m", "unittest", "discover", "-s", "tests"]],
  "timeout_seconds": 900,
  "review_high_risk": false
}
```

Register it:

```bash
tools/make_profile.py --identity notes --path /path/to/notes > notes-profile.json
shipwright repo add notes /path/to/notes notes-profile.json
```

## Keep scope small

`--scope` is literal: a path, not a glob. If the work legitimately spans several files,
list them. A task that must touch "everything" is a sign the objective is too big.

## Test-command discipline

- One command per array element you want run separately; each gets a private scratch dir.
- Prefer a command that fails loudly. A command that exits 0 without running tests gives
  you evidence of nothing.
- Do not put a network-fetching install step in the test command; the sandbox denies
  network by design.

## Reviewing risk

Set `review_high_risk: true` for security-sensitive code, and configure the Reviewer on a
genuinely separate provider. Route distinctness is a configuration discipline, not
something the control plane verifies.

## Refreshing a profile

When the repository advances legitimately:

```bash
shipwright repo refresh notes notes-profile.json
```

Refresh is only allowed for the same repository identity at the same path. A repository
swapped into the path is refused.

## Monorepos

Register the subproject or use a wrapper test command. Shipwright copies the checkout it is
given; a large monorepo makes verification slow, so scope the profile where you can.

## Repositories Shipwright should not touch yet

- Repositories whose tests need production credentials.
- Repositories with generated code that requires network access to regenerate.
- Repositories that are linked worktrees of a shared checkout you also use for unrelated
  work: custody is per Git common directory, so a hold would block that shared checkout.
