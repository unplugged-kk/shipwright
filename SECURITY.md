# Security policy

## Reporting a vulnerability

Report privately through GitHub's **Report a vulnerability** (Security → Advisories)
on this repository. Do not open a public issue for a suspected vulnerability.
Please include a reproduction and the affected version/commit.

We aim to acknowledge within 5 working days. This is a volunteer-run project; there
is no paid bug bounty.

## Supported versions

Only `main` is supported. There are no maintenance branches yet.

## What Shipwright defends against, and what it does not

Shipwright assumes **the local machine, the local journal and the operator are
trusted**. The threat it addresses is *a candidate change trying to escape the
verification or review boundary*, not a compromised host.

Read these before running model-written code:

- [`docs/limitations/SECURITY_LIMITATIONS.md`](docs/limitations/SECURITY_LIMITATIONS.md)
- [`docs/architecture/SECURITY_MODEL.md`](docs/architecture/SECURITY_MODEL.md)

Non-negotiable statements:

- A git worktree is **not** a security boundary.
- Containment of candidate tests is **not** containment of the agent worker. Managed roles
  are launched with tools, MCP and extensions disabled, but the harness process and the
  provider extension still run as your user, unsandboxed.
- The current sandbox does **not** enforce CPU, memory, PID or disk quotas.
- A descendant that detaches before it is observed cannot be fully attributed by
  ordinary process scans.
- Evidence, custody records and provider receipts are not cryptographically signed;
  anyone who can write the local store can affect them.
- Managed verification refuses to run rather than pretend it is contained when an OS
  containment backend is unavailable.

## Secrets

Shipwright never reads credentials from repository configuration and never writes
them to the journal. Provider authentication stays in the provider's own tooling.
`config/routes.example.json` ships **disabled** with a placeholder account, and an account
must additionally be permitted via `SHIPWRIGHT_PERMITTED_ACCOUNT` (empty by default).

## Reporting a security *limitation*

The limitations above are known and documented. If you believe one is wrong, or you
have found a way for a candidate change to bypass verification, review or custody,
that is a vulnerability — report it privately.
