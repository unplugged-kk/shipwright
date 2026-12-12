# Installation

## Supported and tested environment

| Component | Minimum | Notes |
|---|---|---|
| Python | 3.11 | standard library only; no `pip install` needed |
| Git | 2.31 | `rev-parse --path-format=absolute` and worktrees |
| Bubblewrap (`bwrap`) | 0.6 | candidate-test containment; Linux only |
| Agent harness | Pi | default and only qualified harness |
| OS | Linux | qualified for sandboxed verification |

macOS and Windows: the CLI and journal work, but **candidate-test containment is not
qualified**. Managed verification refuses rather than degrading. See
[`limitations/PLATFORM_SUPPORT.md`](limitations/PLATFORM_SUPPORT.md).

## Install (no build step)

```bash
git clone https://github.com/unplugged-kk/shipwright.git
cd shipwright
./bin/shipwright doctor
```

There is nothing to compile and nothing to install into site-packages. `bin/shipwright`
is a small POSIX shim; the implementation lives in `factory/` and imports only the
standard library.

Put it on your `PATH` if you like:

```bash
export PATH="$PWD/bin:$PATH"
shipwright doctor
```

Or use the Makefile:

```bash
make doctor     # environment check
make test-fast  # offline suites that need no Bubblewrap
make test       # full offline suite
```

## Dependencies

```bash
# Debian / Ubuntu
sudo apt-get install -y python3 git bubblewrap

# Fedora
sudo dnf install -y python3 git bubblewrap
```

Shipwright has **zero third-party Python dependencies** and ships no vendored code. The
external tools above are invoked, not bundled. See [`../NOTICE`](../NOTICE).

## Store location

The local store defaults to `./.shipwright` and is overridden with `--store` or
`SHIPWRIGHT_STORE`. It holds the journal, task/gate tables, registered repository
profiles, worker runtime records and evidence references.

**Never commit the store.** It contains execution logs, diffs and operator notes.
`.gitignore` covers `.shipwright/` already.

```bash
export SHIPWRIGHT_STORE="$HOME/.local/state/shipwright"
./bin/shipwright init
```

## Verifying the installation

```bash
./bin/shipwright doctor            # JSON capability report, exit 1 if a required check fails
make imports                       # import-boundary check
make docs                          # documentation link check
```

`doctor` checks Python, Git, Bubblewrap, harness binary, store writability and platform
containment support. It makes no network request and no model call.

## Upgrading

```bash
git pull --ff-only
./bin/shipwright doctor
make test-fast
```

The journal is append-only and replayed on open, so an upgrade normally needs no
migration. If a future release changes the journal schema, its `CHANGELOG.md` entry will
say so and the replay code refuses an unreadable schema rather than guessing.

## Uninstalling

Delete the checkout and your store directory. Nothing is installed system-wide and no
systemd unit, cron job or shell hook is created.
