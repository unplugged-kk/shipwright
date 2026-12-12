# Getting started

This page orients you in five minutes. It makes no network requests and no model calls.

## 1. What you are installing

Shipwright is a **control plane**, not an agent and not a deployment system. It records a
bounded task, gets a human to approve the plan, runs one worker attempt, verifies the
exact candidate in a sandbox, gets an independent review, and asks a human to approve the
exact commit before calling the result deliverable.

Shipwright does **not** merge, deploy, or ship anything itself.

## 2. The three things that stay separate

| Thing | What it is |
|---|---|
| the factory installation | this repository, containing the CLI and control plane |
| the target repository | the app you point the factory at (registered with `repo add`) |
| the agent harness | the CLI that runs a model session (Pi is the default) |

A common first mistake is assuming the factory *is* the project. It is not: you register
your own repository as the target. See [`guides/FIRST_PROJECT.md`](guides/FIRST_PROJECT.md).

## 3. Orientation

```bash
make doctor            # or ./bin/shipwright doctor
cat docs/QUICKSTART.md
```

Then read, in order:

1. [`INSTALLATION.md`](INSTALLATION.md) — prerequisites and a clean install
2. [`QUICKSTART.md`](QUICKSTART.md) — a full offline walkthrough
3. [`architecture/OVERVIEW.md`](architecture/OVERVIEW.md) — how the boundaries fit
4. [`limitations/SECURITY_LIMITATIONS.md`](limitations/SECURITY_LIMITATIONS.md) — read this
   *before* running model-written code

## 4. What "works without a model" means

You can install, inspect, plan, approve, register repositories and validate the
environment with no provider account. Model-backed work (Scout/Planner/Ship/Reviewer) is
an explicitly configured step that needs a harness and a provider route. See
[`CONFIGURATION.md`](CONFIGURATION.md).

## 5. Where to go next

- Building your first managed task: [`guides/FIRST_PROJECT.md`](guides/FIRST_PROJECT.md)
- Day-to-day operation: [`OPERATIONS.md`](OPERATIONS.md)
- Something is wrong: [`TROUBLESHOOTING.md`](TROUBLESHOOTING.md)
