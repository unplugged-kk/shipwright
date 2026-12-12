# Release process

Shipwright is versioned with [SemVer](https://semver.org/spec/v2.0.0.html); there is no
published package yet, so a release is a Git tag plus notes.

## Pre-release checklist

1. `make check` passes (imports, offline suite, documentation links).
2. `make sandbox`, `make mutations`, `make journal-faults` pass on Linux with Bubblewrap.
3. `./bin/shipwright doctor` is clean.
4. Documentation matches behaviour; every new limitation is written down.
5. `CHANGELOG.md` has an entry for the version, and `Unreleased` is empty.
6. No secrets: run a full-text scan for key and token shapes, and read every hit.
7. No personal account identifiers, private paths or machine-specific values in code, tests,
   docs or examples.
8. The capability matrix in
   [`../limitations/PLATFORM_SUPPORT.md`](../limitations/PLATFORM_SUPPORT.md) still tells the
   truth — in particular, nothing unqualified has been promoted.

## Cutting the release

```bash
git tag -a v0.1.0 -m "Shipwright 0.1.0"
git push origin v0.1.0
```

Create the GitHub release from the tag with the changelog section as the body.

## What a release does not mean

A tag is not an operational qualification. Resource quotas, provider billing and macOS
containment stay exactly as documented regardless of version number.

## Post-release

Do not back-port features into `main` from a release branch; `main` is the only supported
line. If a security fix is needed, release a patch version.
