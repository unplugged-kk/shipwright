# Verification and evidence

Verification answers one question: **did these exact inputs pass these exact commands,
under a contained backend, at this exact commit?**

## Inputs

Before a verification run, Shipwright materialises the candidate:

- tracked, untracked and **ignored** files are copied (an ignored file is a readable
  input, so it counts);
- symlink text and targets are preserved and fingerprinted;
- Git metadata needed by the tests is copied read-only;
- the digest covers paths, content, modes, ownership and modification times.

The candidate worktree is then mounted read-only, and each command gets a **private**
scratch `HOME`/`TMPDIR`, so one command's build output cannot become the next command's
input.

```mermaid
flowchart TB
  H["host checkout"] -->|materialise| S["private snapshot (read-only mounts)"]
  S --> C1["command 1 + private /tmp"]
  S --> C2["command 2 + private /tmp"]
  C1 --> R1[result + digests]
  C2 --> R2[result + digests]
  R1 --> E[evidence record]
  R2 --> E
```

## What the evidence records

- the candidate input digest and the materialised snapshot digest per command;
- each command's exit status, stdout/stderr digests and bounded tails;
- the sandbox backend actually used;
- runtime provenance, explicitly labelled: **source integrity is attested; host toolchain
  reproducibility is not** (`host-mounts-not-fingerprinted`);
- an evidence version and an evidence id stable per commit.

## What it does not claim

- The host toolchain (compilers, interpreters, system libraries) is not fingerprinted.
- Copying is not atomic: a host writer with same-user rights could race the copy. The
  digest of what was copied is recorded, and drift invalidates the evidence.
- The sandbox is not a resource limit.
- A refusal is not evidence of passing.

## Delivery gate

`delivery_gate` re-checks, at delivery time, that the evidence corresponds to the commit
being approved and that the review matches it. A moved commit, missing evidence or a
refused Git boundary prevents delivery; it never produces a "delivered anyway" record.
