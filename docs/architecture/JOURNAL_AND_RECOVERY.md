# Journal and recovery

## Design

The journal (`events.tsv` plus segments under `journal/`) is append-only, fsynced and
replayed on every open. `tasks.tsv` and `gates.tsv` are projections: if they disagree with
the journal, the journal wins and the projection is rebuilt.

Recovery is therefore cheap: there is no repair language to learn and no migration step
for a normal upgrade. A journal that cannot be parsed is refused, not guessed at.

```mermaid
flowchart TB
  E["events.tsv (append, fsync, rename)"] --> R[replay]
  R --> S[state: tasks, gates, custody, evidence refs]
  S --> D{dispatch allowed?}
  D -->|custody held / unreconciled| N[refuse]
  D -->|clean| Y[reserve a stage]
```

## Fault injection

`factory/test-shipwright-journal-faults.py` injects the failures that a filesystem alone
cannot produce (an applied-but-unremovable commit, a malformed schema, surrogate input,
external edit before commit). It runs the real code path in-process:

```bash
make journal-faults
```

## Recovery rules

| Situation | Behaviour |
|---|---|
| Crash after journal commit, before projection rebuild | replay rebuilds the projection |
| Crash after journal commit, before marker write | journal hold still gates dispatch; reviewer/operator can release it |
| Marker on disk, no journal event (interrupted write) | reconciled into the journal before release; the hold stays until then |
| Unreadable/foreign marker | treated as an unresolved hold (fail closed) |
| Marker names a repository path that changed | treated as an unresolved hold, never dropped |

## What recovery does not do

- It cannot prove a process is gone. Only evidence and an operator attestation can
  release a hold.
- It does not attribute a descendant that detached before observation.
- It does not repair a hand-edited projection; it overwrites it from the journal.

## Custody

Custody markers live in the repository's **Git common directory**
(`<common>/.shipwright-custody`), resolved from the filesystem only — never through the
Git boundary. A boundary refusal therefore cannot relocate a hold, and every store,
runtime directory and worktree of that repository consults the same record.

Release is crash-safe: the marker exists before the journal event, an interrupted write
is reconciled rather than lost, and the marker is removed only after the release commits,
via retained, digest-verified operator evidence.
