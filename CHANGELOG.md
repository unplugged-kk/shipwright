# Changelog

All notable changes to Shipwright are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added — 0.1.0, first public extraction
- Standalone extraction of the Software Factory control plane: one task journal, one
  scheduler, one approval authority, one delivery gate.
- `shipwright` CLI with `doctor`, `init`, `repo`, `mandate`, `supervisor`, `worker`,
  `report`, `status`, `inbox`, `metrics`, `costs` and `trace` commands.
- Managed lifecycle: plan approval by digest, attempt budget, exact-commit test
  authorisation, independent review, exact-SHA delivery approval.
- Journal with replay, recovery and custody, including `confirm-stopped` with retained
  operator evidence.
- Pi agent harness as the default adapter, with a documented harness interface.
- Provider-neutral routing with fail-closed entitlement checks and no fallback,
  substitution or API-key path.
- Linux Bubblewrap candidate-test containment over materialised read-only inputs.
- Offline test suite: scheduler, workers, evidence, sandbox, repositories, CLI,
  providers, quota, inbox, telemetry, journal fault injection and mutation coverage.
- GitHub Actions CI (offline suites, containment, mutation coverage, doc links).

### Not included in 0.1.0
- Any harness other than Pi (interface documented, no adapter qualified).
- macOS or Windows containment.
- CPU, memory, PID or disk quota enforcement.
- Automatic merge, pull-request creation or deployment.
