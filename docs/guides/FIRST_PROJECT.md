# Your first managed project

This guide takes a small real repository through the full managed lifecycle. It assumes
you have completed [`../QUICKSTART.md`](../QUICKSTART.md) and have a route whose
entitlement is verified (otherwise stop at step 3 — those steps are offline).

## 1. Register the target repository

```bash
shipwright repo add notes /path/to/notes-app --profile ./my-profile.json
shipwright repo show notes
```

The profile pins the label, path, HEAD, the test commands the factory may run, the
timeout, and whether review is high-risk. A profile is a contract: widening the test
commands later is a deliberate act, not something a task can do.

## 2. Create the mandate

```bash
shipwright mandate create "Add a --tag filter to the list command" \
  --repo notes --scope src/list.py --scope tests/test_list.py
```

The scope is the only file set the task may change. Start small: one vertical slice that a
user can observe, not a refactor.

## 3. Plan (uses the route)

```bash
shipwright mandate propose notes.1
shipwright mandate show notes.1        # read the plan and its digest
```

Scout reads the repository; Planner drafts a bounded plan. Both are recorded. If the
route refuses (unverified entitlement, unsupported interface), that is a typed refusal —
there is no fallback to another model.

## 4. Approve the plan

```bash
shipwright mandate approve-plan notes.1
```

Approval binds to the **plan digest**. If anything rewrites the plan afterwards, approval
no longer applies.

## 5. One attempt

```bash
shipwright supervisor run --max-stages 1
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
shipwright supervisor run --max-stages 1
```

Verification runs the profile's commands inside Bubblewrap against materialised read-only
inputs and records the digests. If containment is unavailable, this step refuses.

## 7. Independent review

The Reviewer is reserved automatically after verification. It must use a different provider
route and must approve the **exact commit**. "Changes requested" returns the task with the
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
