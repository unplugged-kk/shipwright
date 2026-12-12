# Contributing to Shipwright

Thanks for helping. This project is deliberately narrow: a bounded, evidence-driven
control plane. The fastest way to get a change merged is to keep it inside that scope.

## Before you start

- **Bug or security issue?** Security: see [`SECURITY.md`](SECURITY.md) and report
  privately. Bugs: open an issue with a reproduction against `main`.
- **New capability?** Open an issue first. Features that add a second scheduler,
  journal, approval authority or delivery gate will be declined by design.

## Development setup

Requirements: Python 3.11+, Git 2.30+. Bubblewrap is needed only for containment tests.

```bash
git clone https://github.com/unplugged-kk/shipwright.git
cd shipwright
./bin/shipwright doctor
make imports     # import boundaries
make test-fast   # suites that do not need Bubblewrap
make test        # full offline suite (Linux)
```

No third-party Python dependencies exist, and none should be added unless there is a
strong, justified reason.

## What CI checks

`make check` runs the import-boundary check, the offline suite and the documentation
link check. The workflow also runs containment tests (needs Bubblewrap), journal fault
injection, and mutation coverage. All CI is offline: **no test may call a paid model,
contact a provider API, or write to a user's repository.**

## Code expectations

- Standard library only; no new runtime dependencies without discussion.
- Keep the boundaries in [`docs/architecture/OVERVIEW.md`](docs/architecture/OVERVIEW.md)
  intact. A harness must never gain approval authority; a model response must never
  authorise shell execution, approve a plan, bypass tests or approve delivery.
- Fail closed. If containment, evidence or custody cannot be established, refuse — do
  not degrade silently to an unverified path.
- Every behaviour change needs a test that fails before it. Non-trivial logic needs a
  negative test, not just a happy path.
- Match the surrounding style; comments explain *why*, not *what*.

## Tests

Every test must be deterministic and offline. Run the relevant suite before opening a
PR and paste the actual command and exit status. Do not disable or loosen a test to
make CI pass — see [`docs/development/TESTING.md`](docs/development/TESTING.md).

## Commits and pull requests

- One logical change per PR; a clear title and a body that explains the *why*.
- Conventional prefixes (`feat:`, `fix:`, `docs:`, `chore:`) are welcome.
- Do not add co-author attributions for tooling.
- Update documentation in the same PR when behaviour changes. Update
  [`CHANGELOG.md`](CHANGELOG.md) under `Unreleased`.
- Do not bump versions or edit generated files.

## Licensing of contributions

By contributing you agree that your contribution is licensed under the project's
[Apache-2.0](LICENSE) license, and that you have the right to submit it. Do not paste
code from a project whose license is incompatible with Apache-2.0. If you adapt
third-party code, say so in the PR and add the required attribution to
[`NOTICE`](NOTICE).

## Code of conduct

Participation is covered by [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md).
