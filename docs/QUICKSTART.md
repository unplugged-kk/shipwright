# Quickstart — a complete offline run

This walkthrough uses **no model calls and no provider account**. It initialises a store,
registers a scratch repository, records a task, and shows the approval gates refusing and
accepting work. Every command is offline.

## 0. Check the environment

```bash
./bin/shipwright doctor
```

Exit 1 means a required check failed (Python version, Git, or store writability).
Bubblewrap and the harness are reported but optional at this stage.

## 1. Create a store

```bash
export SHIPWRIGHT_STORE="$PWD/.quickstart-store"
./bin/shipwright init
./bin/shipwright status
```

## 2. Make a scratch target repository

The factory acts on **your** repository, not on itself:

```bash
mkdir -p /tmp/hello-ship && cd /tmp/hello-ship
git init -q -b main
printf 'def greet(name):\n    return f"hello {name}"\n' > app.py
printf 'from app import greet\nassert greet("world") == "hello world"\n' > test_app.py
git add -A && git -c user.name=demo -c user.email=demo@example.invalid commit -qm "init"
```

## 3. Register it

```bash
cd /path/to/shipwright
./bin/shipwright repo add hello /tmp/hello-ship --profile ./config/profile.example.json
./bin/shipwright repo show hello
```

The profile pins the label, canonical path, HEAD and the test commands the factory is
allowed to run.

## 4. Record a task

```bash
./bin/shipwright task create "Add a greeting for an empty name" --scope app.py
./bin/shipwright task list
```

`--scope` is the only file set the task may touch. Anything outside it is refused.

## 5. Watch a gate refuse

```bash
./bin/shipwright approve demo.1            # no plan proposed yet -> refused
./bin/shipwright task show demo.1
```

A refusal is a real refusal: nothing is recorded as approved, and the task state does not
advance. This is the property that makes the rest of the system trustworthy.

## 6. Inspect the journal

```bash
./bin/shipwright report
./bin/shipwright trace demo.1 --format json > /tmp/trace.json
```

`trace` exports one task from the **local journal**. It is correlation within this store,
not a full execution timeline.

## 7. Recover after an interruption

```bash
./bin/shipwright supervisor recover        # reconcile an interrupted run
./bin/shipwright supervisor status
```

If an execution cannot be proven stopped, the repository keeps its custody hold and
further dispatch is refused. Release requires evidence:

```bash
./bin/shipwright supervisor confirm-stopped demo.1 <worker-id> --evidence ./inspection.txt
```

The artifact is retained, its SHA-256 and your operator label are journaled, and the
release is recorded as **operator-attested** — an attestation, not machine proof of
absence.

## 8. Model-backed work (separate, opt-in)

A managed mandate needs a harness and a route whose entitlement is verified:

```bash
./bin/shipwright mandate create "Add greeting fallback" --repo hello --scope app.py
./bin/shipwright mandate propose demo.1        # Scout + Planner (uses the route)
./bin/shipwright mandate approve-plan demo.1   # human approval, by digest
./bin/shipwright supervisor run --max-stages 1
```

There is **no fallback**: an unavailable route or unverified entitlement is a refusal, not
a retry through another model. See
[`architecture/WORKERS.md`](architecture/WORKERS.md) for the full lifecycle.
