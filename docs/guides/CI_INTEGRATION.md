# CI integration

Shipwright is designed to be safe inside CI: offline, deterministic, and refusing rather
than degrading.

## What to run in CI

```bash
./bin/shipwright doctor    # environment report; exits 1 if a required check fails
make check                                       # imports, offline suites, doc links
```

`--require-containment` is a hard, unconditional gate: every invocation refuses, so a job
that runs *through* the factory cannot execute at all. Use it where the guarantee you want
is "nothing runs", not where you want to run.

## Recommended job shape

```yaml
jobs:
  shipwright:
    runs-on: ubuntu-latest          # Linux: the only qualified containment platform
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: '3.11' }
      - run: sudo apt-get update && sudo apt-get install -y bubblewrap
      - run: ./bin/shipwright doctor
      - run: make check
```

## Things CI must not do

- No paid model calls in CI. Model smoke tests are opt-in and cost-authorised.
- No provider credentials in CI for the default suite.
- No writes to a user's repository from a test.

## Using Shipwright *as* the CI for a target project

Register the target in a dedicated store on the runner, authorise the exact commit, and run
one bounded stage:

```bash
export SHIPWRIGHT_STORE="$RUNNER_TEMP/shipwright-store"
./bin/shipwright init
./tools/make_profile.py --identity target --path "$GITHUB_WORKSPACE" > /tmp/target.json
./bin/shipwright repo add target "$GITHUB_WORKSPACE" /tmp/target.json
./bin/shipwright supervisor run <mandate-id> --iterations 1
```

Keep the store as a CI artifact if you want the evidence; never commit it.

## Caching

Nothing needs caching — there are no dependencies to install. Cache the store only if you
understand that evidence is tied to a specific store and commit.
