# Your first managed project

This guide takes a small real repository through the full managed lifecycle. It assumes
you have completed [`../QUICKSTART.md`](../QUICKSTART.md) and have a route whose
entitlement is verified (otherwise stop at step 3 — those steps are offline).

## 1. Register the target repository

```bash
tools/make_profile.py --identity notes --path /path/to/notes-app > notes-profile.json
shipwright repo add notes /path/to/notes-app notes-profile.json
shipwright repo show notes
```

The profile pins the label, path, HEAD, the test commands the factory may run, the
timeout, and whether review is high-risk. A profile is a contract: widening the test
commands later is a deliberate act, not something a task can do.

## 2. Create the mandate

```bash
shipwright mandate create notes.1 notes plan.json
```

A mandate is created from a plan document: `plan.json` names the tasks, each with its own
`scope` (the only file set that task may change), `tests`, `max_attempts` and `timeout`.
Start small: one vertical slice a user can observe, not a refactor. Write the plan yourself
or have Planner draft it (step 3) and review it before approving.

## 3. Plan (uses the route)

```bash
shipwright mandate propose notes.1 ...     # see `shipwright mandate propose --help`
shipwright mandate show notes.1
```

Scout reads the repository; Planner drafts a bounded plan. Both are recorded. If the
route refuses (unverified entitlement, unsupported interface), that is a typed refusal —
there is no fallback to another model.

## 4. Approve the plan

```bash
shipwright mandate approve-plan notes.1 <plan_sha>
```

The exact SHA is required: approval binds to the plan digest, so anything that rewrites the
plan afterwards invalidates it.

Approval binds to the **plan digest**. If anything rewrites the plan afterwards, approval
no longer applies.

## 5. One attempt

```bash
shipwright supervisor run notes.1 --iterations 1     # add --allow-model-calls to dispatch
shipwright worker list
shipwright task show notes.1
```

A Ship attempt edits only within the approved scope. A diff outside scope is refused. If
the attempt fails, the task returns to `REVIEW_PENDING` with a bounded retry brief; the
attempt budget is finite.

## 6. Authorise tests at the exact commit

```bash
shipwright task show notes.1            # note the candidate commit
shipwright supervisor authorize-tests notes.1 <commit>
shipwright supervisor run notes.1 --iterations 1
```

Verification runs the profile's commands inside Bubblewrap against materialised read-only
inputs and records the digests. If containment is unavailable, this step refuses.

## 7. Independent review

The Reviewer is reserved automatically after verification. It runs as a separate attempt and must approve the **exact commit**. Configure it on a
different provider route. "Changes requested" returns the task with the
verdict recorded.

## 8. Approve delivery

```bash
shipwright supervisor delivery-status notes.1
shipwright supervisor approve-delivery notes.1 <commit>
```

If the commit moved since review, delivery is refused and the task becomes `STALE`.
Shipwright does not push, merge or deploy: it gives you an approved candidate and the
evidence to trust it.

## 9. What you should have at the end

- a task in `COMPLETED` with an approved exact SHA;
- evidence: input and snapshot digests, per-command results, sandbox backend;
- a review verdict bound to that SHA;
- a delivery-gate result;
- the patch, retained under the store.

That is a delivery candidate. Deploying it is your call and outside this project.
