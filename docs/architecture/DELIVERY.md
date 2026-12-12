# Review and delivery

Delivery is the last gate and the narrowest one. Shipwright produces a **delivery
candidate**; a human decides what happens to it.

```mermaid
sequenceDiagram
  participant O as operator
  participant S as supervisor
  participant R as reviewer
  participant G as delivery gate
  O->>S: authorize-tests task COMMIT
  S->>S: run contained verification, record evidence
  S->>R: reserve independent review (different route)
  R-->>S: verdict bound to COMMIT
  O->>S: approve-delivery task COMMIT
  S->>G: re-verify evidence + verdict + exact SHA
  alt all match
    G-->>S: deliverable
    S->>S: task COMPLETED
  else SHA moved or evidence missing
    G-->>S: refusal
    S->>S: task STALE (or typed refusal, no state advance)
  end
```

## Rules

- Approval is by **exact SHA**. Approving a branch or "latest" is not supported.
- The review verdict must reference an identity different from the author; configure the
  reviewer on a different provider route (not verified in code).
- The gate re-verifies at delivery time; it does not trust an earlier `DELIVERY_READY`.
- A Git security refusal at this gate is typed (`git_configuration_refused`) and recorded;
  delivery does not proceed.
- `COMPLETED` means *the delivery candidate was approved*, not that anything was deployed.

## What Shipwright will not do

- Push, merge, create a pull request, or deploy.
- Change a repository's branch or tags.
- Record a delivery when the commit moved.

`prepare-pr`, `monitor-pr` and `record-pr` help a human prepare and record a PR that the
human creates and merges. They verify; they do not write to a forge.

## After delivery

The delivered evidence — plan digest, worker sessions, input and snapshot digests,
verification results, verdict, gate result and the final patch — is retained under the
store so the decision can be audited later.
