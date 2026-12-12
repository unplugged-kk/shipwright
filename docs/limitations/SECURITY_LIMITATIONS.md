# Security limitations

Read this before running model-written code. Every item below is a known, accepted limit;
none is a bug report waiting to happen.

## 1. The agent worker is not sandboxed

Bubblewrap contains **candidate tests**, not the agent harness. Pi and any extension it
loads run as your user with ordinary permissions. Role tool policies restrict what the
agent is asked to do; they are not an OS boundary.

**Consequence:** only run Shipwright on a machine you would let that agent use directly.

## 2. No resource quotas

CPU, memory, PID count and disk are unbounded. A runaway candidate can exhaust the host.
Bubblewrap provides isolation, not quotas. Enforcement needs a delegated cgroup subtree and
a storage quota provisioned by the host owner — not present in the reference environment.

## 3. Detached descendants

If a process both leaves the observed session and reparents before it is seen, an ordinary
`/proc` scan cannot attribute it. Shipwright handles the *detectable* case conservatively
(unproven quiescence records custody and blocks dispatch), and does not claim the
undetectable case is contained.

## 4. The local store is trusted, not tamper-evident

Evidence, custody records and provider receipts are written by the same trusted process that
owns the journal. They are **not signed**. Anyone who can write the store can alter or forge
them and can already authorise work directly. Protect store permissions and backups.

## 5. Verification inputs are copied, not atomically snapshotted

Inputs are materialised into a private copy and mounted read-only, and the digest of what
was copied is recorded. A same-user writer racing the copy is outside the threat model. Host
toolchain reproducibility is not attested (`host-mounts-not-fingerprinted`).

## 6. The Git boundary is fail-closed, not immutable

Environment-supplied configuration and `include`/`includeIf` are refused, filters are
neutralised and a change between validation and execution is detected and refused. Stock Git
re-reads configuration in each process, so a racing writer inside that gap is out of scope.

## 7. macOS and Windows

No qualified candidate-test containment exists. Managed verification refuses rather than
running uncontained. Do not read "the CLI works on macOS" as "verification is safe there".

## 8. Operator attestation is not proof

Releasing a custody hold requires an inspection artifact and records who released it and
why. That is an attestation of what a human checked, not machine evidence that a process is
gone.

## 9. Provider billing honesty

An OAuth login is not proof of included-only billing. Where billing is unknown it stays
unknown and dispatch is refused. A route marked included-only by an adapter boolean is not
qualified.

## 10. Scope enforcement is literal

`--scope` is a path, not a glob. A diff outside the approved scope is refused, but scope
does not model semantic impact: a change to one file can still break behaviour elsewhere.

## Reporting

If you find a way for a candidate to bypass verification, review or custody, that is a
vulnerability — report it privately per [`../../SECURITY.md`](../../SECURITY.md).
