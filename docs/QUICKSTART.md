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
mkdir -p src tests
printf 'def greet(name):\n    return f"hello {name}"\n' > src/app.py
printf 'import sys; sys.path.insert(0, "src")\nfrom app import greet\nassert greet("world") == "hello world"\n' > tests/test_app.py
printf 'all:\n\tpython3 tests/test_app.py\n' > Makefile
git add -A && git -c user.name=demo -c user.email=demo@example.invalid commit -qm init
```

## 3. Register it

A registration needs an observed profile. Generate one; do not hand-write it:

```bash
cd /path/to/shipwright
./tools/make_profile.py --identity hello --path /tmp/hello-ship > /tmp/hello.json
./bin/shipwright repo add hello /tmp/hello-ship /tmp/hello.json
./bin/shipwright repo list
```

The profile pins the path, the observed HEAD, the detected test command and the platform.
Guessed facts are marked `"confidence": "low"` so you know what to check.

## 4. Record a manual task and watch a gate refuse

```bash
./bin/shipwright task create "Add a greeting for an empty name" --id demo.1
./bin/shipwright task list
./bin/shipwright approve demo.1     # no gate is pending -> refused, nothing advances
```

A refusal is a real refusal: no state advances and no success line is printed. That is the
property that makes the rest of the system trustworthy. (`task`/`approve` are the manual
tracker; they print a deprecation notice naming the managed equivalent.)

## 5. Inspect the journal

```bash
./bin/shipwright report
./bin/shipwright trace demo.1
```

`trace` exports one task from the **local journal**: correlation inside this store, not a
full execution timeline.

## 6. Recover after an interruption

```bash
./bin/shipwright supervisor recover
./bin/shipwright supervisor status
```

If an execution cannot be proven stopped, the repository keeps its custody hold and further
dispatch is refused. Release requires evidence:

```bash
./bin/shipwright supervisor confirm-stopped demo.1 <worker-id> --evidence ./inspection.txt
```

The artifact is retained, its SHA-256 and your operator label are journaled, and the release
is recorded as **operator-attested** — an attestation, not machine proof of absence.

## 8. Model-backed work (separate, opt-in)

A managed mandate needs a harness and a route whose entitlement is verified:

A mandate is created from an approved plan document, so the shape is:
`mandate create <id> <repository> <plan.json>`, then `propose`, then `approve-plan <id> <plan_sha>`,
then `supervisor run <id> --allow-model-calls` (model calls require the explicit flag).
`--iterations N` bounds a run; there is no `--max-stages`. See
[`guides/FIRST_PROJECT.md`](guides/FIRST_PROJECT.md) for the ordering and the plan schema.

There is **no fallback**: an unavailable route or unverified entitlement is a refusal, not
a retry through another model. See
[`architecture/WORKERS.md`](architecture/WORKERS.md) for the full lifecycle.
