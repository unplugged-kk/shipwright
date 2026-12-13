# SPDX-License-Identifier: Apache-2.0
"""Execution security for the factory: hardened host Git and a sandboxed test runner.

Model-written candidate code runs only when the factory executes approved test
commands. Two boundaries keep that code off the host:

- Every factory-owned Git call runs with an allowlisted environment and with
  command-line configuration that switches off what a repository config can use
  to run a host command (fsmonitor, hooks, pagers, external diff, ssh, helpers).
- Candidate test commands run under Bubblewrap: system directories read-only,
  managed candidate inputs copied and mounted read-only, private HOME and TMPDIR,
  no network, no inherited environment, a private PID namespace that dies with
  the runner. There is no unsandboxed fallback.

Neither is kernel-level isolation: the sandbox runs as the same user under an
unprivileged user namespace, and it sets no CPU, memory, process-count or disk
limits beyond the caller's wall-clock timeout and output cap.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

# `-c` on the command line wins over repository, global and system config.
GIT_HARDENING = (
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.pager=cat",
    "-c", "core.sshCommand=false",
    "-c", "diff.external=",
    "-c", "credential.helper=",
    "-c", "protocol.allow=never",
    "-c", "protocol.file.allow=always",
    "-c", "submodule.recurse=false",
)
_ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "TZ")

# /nix/store and the profiles, never all of /nix: the Nix daemon socket under
# /nix/var/nix/daemon-socket is reachable through a bind mount despite --unshare-net.
SYSTEM_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32",
               "/nix/store", "/nix/var/nix/profiles")
# Host config and state that live under the /usr bind are hidden behind empty tmpfs.
USR_MASK = ("/usr/local/etc", "/usr/local/var")
# Only what programs need from /etc, never all of it: it can hold credentials
# (/etc/nix/netrc, /etc/ssl/private) and service configuration. A bind follows
# symlinks, so an /etc entry pointing into a static store resolves without mounting it.
ETC_ALLOW = ("ld.so.cache", "ld.so.conf", "ld.so.conf.d", "alternatives", "passwd", "group",
             "nsswitch.conf", "localtime", "ssl/certs")
# What Git inside the sandbox may see of the repository config: format and
# layout only. Remote URLs (and tokens embedded in them) and everything else stay out.
GIT_CONFIG_KEEP = ("core.repositoryformatversion", "core.bare", "core.filemode", "core.symlinks",
                   "core.ignorecase", "core.precomposeunicode", "core.logallrefupdates")
SANDBOX_HOME = "/tmp/home"
SANDBOX_ENV = "SHIPWRIGHT_TEST_SANDBOX"  # Retired: kept only to refuse configurations that set it.

# In-process seam for unit tests that cannot run Bubblewrap. It is deliberately
# not reachable from the environment or any CLI, and evidence produced under it
# records `sandbox: none`, which delivery and readiness reject.
_FIXTURE_BACKEND = False


def use_fixture_backend(enabled: bool = True) -> None:
    """Enable the unsandboxed test seam in this process only. Never for managed runs."""
    global _FIXTURE_BACKEND
    _FIXTURE_BACKEND = bool(enabled)


class SandboxUnavailable(RuntimeError):
    """Required isolation is missing; nothing was launched."""


class GitRefused(RuntimeError):
    """A factory Git operation was refused because its safety preconditions failed."""


def git_env() -> dict[str, str]:
    """One, deterministic environment for enumeration and every factory Git call.

    Env-supplied Git configuration would bypass repository and include control, so
    it is refused outright. Everything else goes through the allowlist, so a hostile
    or stray variable can never reach the Git subprocess. Built fresh on every call
    so the result always reflects the caller's environment.
    """
    for key in os.environ:
        if (key in ("GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
                or key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_", "GIT_DIR", "GIT_COMMON_DIR"))):
            raise GitRefused(f"environmental Git configuration ({key}) is refused for factory Git operations")
    env = {key: os.environ[key] for key in _ENV_ALLOW if key in os.environ}
    env.setdefault("LANG", "C.UTF-8")
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL="/dev/null", HOME="/nonexistent")
    return env


FILTER_PROPERTIES = ("clean", "smudge", "process", "required")
def _list_config(cwd: str, env: dict[str, str]) -> subprocess.CompletedProcess:
    try:
        out = subprocess.run(['git', '-C', cwd, *GIT_HARDENING, 'config', '--null', '--list'],
                             cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise GitRefused("Git filter enumeration timed out; refusing the Git operation") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitRefused("Git filter enumeration failed; refusing the Git operation") from exc
    if out.returncode != 0:
        raise GitRefused("Git filter enumeration exited non-zero; refusing the Git operation")
    if not out.stdout or not out.stdout.endswith(b"\0"):
        raise GitRefused("Git filter enumeration is empty or truncated; refusing the Git operation")
    return out


def _filter_names(cwd: str | os.PathLike, *, env=None):
    """Every content-filter driver plus the effective-configuration identity."""
    cwd, env = os.path.abspath(cwd), git_env() if env is None else env
    out = _list_config(cwd, env)
    try:
        listing = out.stdout[:-1].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GitRefused("Git filter enumeration is undecodable; refusing the Git operation") from exc
    names, seen = set(), set()
    for record in listing.split("\0"):
        key, separator, _ = record.partition("\n")
        lowered = key.lower()
        if lowered.startswith(("include.", "includeif.", "include ", "includeif ")) or lowered in {"include", "includeif"}:
            raise GitRefused("Git conditional includes are refused; the configuration must be self-contained")
        if not re.fullmatch(r"[a-zA-Z0-9-]+\.[a-zA-Z0-9-].*", key):
            raise GitRefused("malformed Git configuration record; refusing the Git operation")
        section, _, remainder = key.partition(".")
        if section.lower() != "filter":
            continue
        name, _, prop = remainder.rpartition(".")
        identity = name, prop.lower()
        if not name or "=" in name or not separator or prop.lower() not in FILTER_PROPERTIES or identity in seen:
            raise GitRefused("ambiguous Git filter configuration; refusing the Git operation")
        seen.add(identity)
        names.add(name)
    digest = hashlib.sha256(out.stdout).hexdigest()
    return tuple(sorted(names)), digest


def _filter_overrides(cwd: str | os.PathLike, *, env=None) -> tuple[str, str]:
    """Neutralise every configured content filter; refuse rather than proceed blind."""
    names, digest = _filter_names(cwd, env=env)
    overrides = tuple(
        part for name in names
        for part in ("-c", f"filter.{name}.clean=", "-c", f"filter.{name}.smudge=",
                     "-c", f"filter.{name}.process=", "-c", f"filter.{name}.required=false"))
    return overrides, digest


def git_run(cwd: str | os.PathLike, *args: str, **kwargs) -> subprocess.CompletedProcess:
    """One command-scoped configuration authority: capture, re-verify, execute.

    The validated effective configuration and the operation share one environment
    and working directory. We refuse any `[include]`/`includeIf` (they could import
    a filter from a file we did not enumerate), refuse any environmental Git
    configuration, and re-read the effective configuration immediately before
    launching, refusing if it changed since capture. This is the honest floor:
    stock Git offers no way to make a single command consume a frozen repository
    config file, so every operation re-reads the live file at its own startup.
    The boundary is fail-closed on any detected change or unsupported source, not
    a byte-identical snapshot - the safe operational restriction documented for
    acceptance. No lock is taken, because Git config writes use `.lock`-and-rename
    (not flock), and an exclusive flock would serialise every factory Git call on
    a repo across concurrent harness and worker processes.
    """
    env, cwd = git_env(), os.path.abspath(cwd)
    overrides, digest = _filter_overrides(cwd, env=env)
    _, current = _filter_names(cwd, env=env)
    if current != digest:
        raise GitRefused("Git configuration changed between validation and execution; refusing the operation")
    argv = ["git", "-C", cwd, *GIT_HARDENING, *overrides, *args]
    # Reuse the captured environment: the operation must read exactly what we validated.
    return subprocess.run(argv, cwd=cwd, env=env, **kwargs)


def preflight() -> str | None:
    """Return the Bubblewrap path, or refuse when containment is unavailable.

    Managed verification always requires containment. An inherited
    `SHIPWRIGHT_TEST_SANDBOX` refuses instead of silently downgrading, and the
    only unsandboxed path is the in-process `use_fixture_backend()` test seam.
    """
    if os.environ.get(SANDBOX_ENV):
        raise SandboxUnavailable(
            f"{SANDBOX_ENV} no longer selects a backend; managed verification requires Bubblewrap")
    if _FIXTURE_BACKEND:
        return None
    binary = shutil.which("bwrap")
    if binary is None:
        raise SandboxUnavailable("Bubblewrap (bwrap) is not installed; candidate tests need it")
    try:
        probe = subprocess.run(
            [binary, *_mounts(), "--unshare-all", "--die-with-parent", "--new-session",
             "--clearenv", "--", "true"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SandboxUnavailable(f"Bubblewrap probe failed: {exc}") from None
    if probe.returncode != 0:
        detail = probe.stderr.decode("utf-8", "replace").strip()[:300] or f"exit {probe.returncode}"
        raise SandboxUnavailable(f"Bubblewrap cannot create namespaces here: {detail}")
    return binary


def _mounts() -> list[str]:
    args = []
    for path in SYSTEM_DIRS:
        if os.path.islink(path):
            args += ["--symlink", os.readlink(path), path]
        elif os.path.isdir(path):
            args += ["--ro-bind", path, path]
    for path in USR_MASK:
        real = os.path.realpath(path)  # A symlink's target is what the /usr bind exposes.
        if os.path.isdir(real):
            args += ["--tmpfs", real]
    for name in ETC_ALLOW:
        args += ["--ro-bind-try", f"/etc/{name}", f"/etc/{name}"]
    return args + ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", SANDBOX_HOME]


def _git_dirs(worktree: Path) -> list[Path]:
    out = git_run(worktree, 'rev-parse', '--path-format=absolute', '--git-common-dir', '--git-dir',
                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    dirs = [Path(line) for line in out.stdout.splitlines()]
    if out.returncode != 0 or len(dirs) != 2 or not all(d.is_absolute() and d.is_dir() for d in dirs):
        raise SandboxUnavailable(f"cannot resolve Git metadata for {worktree}")
    common, admin = (d.resolve() for d in dirs)
    return [common] if common == admin else [common, admin]


def sandbox_path() -> str:
    """The host PATH entries that exist inside the sandbox."""
    return ":".join(p for p in os.environ.get("PATH", "").split(":")
                    if any(p == d or p.startswith(d + "/") for d in SYSTEM_DIRS)) or "/usr/bin:/bin"


def _quote(value: str) -> str:
    escapes = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\b": "\\b"}
    return '"' + "".join(escapes.get(c, c) for c in value) + '"'


def _safe_config(src: Path, dst: Path) -> None:
    """Write to `dst` only the format and layout keys of the Git config `src`."""
    out = subprocess.run(["git", *GIT_HARDENING, "config", "--file", str(src), "--list", "-z"],
                         cwd=src.parent, stdin=subprocess.DEVNULL, capture_output=True,
                         env=git_env(), timeout=30)
    if out.returncode != 0:
        raise SandboxUnavailable(f"cannot read Git config {src}: {out.stderr.decode(errors='replace')[:200]}")
    sections: dict[str, list[str]] = {}
    for entry in out.stdout.decode("utf-8", "replace").split("\0"):
        key, _, value = entry.partition("\n")
        section, _, name = key.rpartition(".")
        if key in GIT_CONFIG_KEEP or (section == "extensions" and name):
            sections.setdefault(section, []).append(f"\t{name} = {_quote(value)}\n")
    dst.write_text("".join(f"[{s}]\n" + "".join(lines) for s, lines in sections.items()), encoding="utf-8")


@contextlib.contextmanager
def sandboxed(binary: str | None, worktree: str | os.PathLike, *, read_only_tree=False):
    """The prefix that runs test commands in `worktree`, valid inside the block.

    Built once, before any command runs. The prefix is empty only under the
    in-process `use_fixture_backend()` test seam; managed runs always have one."""
    if binary is None:
        yield []
        return
    with tempfile.TemporaryDirectory(prefix="shipwright-sandbox-") as scratch:
        yield wrap(binary, worktree, [], Path(scratch), read_only_tree=read_only_tree)


def wrap(binary: str | None, worktree: str | os.PathLike, argv: list[str],
         scratch: Path | None = None, *, read_only_tree=False) -> list[str]:
    """Build sandbox argv; `None` is the in-process test seam only.

    `scratch` holds sanitised copies of the Git config and must outlive the command."""
    if binary is None:
        return list(argv)
    if scratch is None:
        raise SandboxUnavailable("a scratch directory for sanitised Git config is required")
    tree = Path(worktree).resolve()
    pointer = tree / ".git"
    if pointer.is_symlink() or not pointer.exists():
        raise SandboxUnavailable(f"{tree} has no .git entry to protect")
    git_dirs = _git_dirs(tree)
    tree_source = tree
    metadata = {directory: directory for directory in git_dirs}
    if read_only_tree:
        try:
            tree_source = shutil.copytree(tree, scratch / 'tree', symlinks=True)
            for index, directory in enumerate(git_dirs):
                metadata[directory] = shutil.copytree(directory, scratch / f'git-{index}', symlinks=True)
        except OSError as exc:
            raise SandboxUnavailable('cannot materialize managed verification inputs') from exc
    git_ro = [arg for dest, source in metadata.items() for arg in ('--ro-bind', str(source), str(dest))]
    configs = []
    for index, (dest, source) in enumerate(metadata.items()):
        candidates = [source / name for name in ('config', 'config.worktree')]
        candidates.extend(sorted(source.glob('worktrees/*/config.worktree')))
        for config_index, config in enumerate(candidates):
            if config.is_symlink():
                raise SandboxUnavailable('symlinked Git configuration is not supported in verification')
            if config.is_file():
                copy = scratch / f'{index}-{config_index}-{config.name}'
                _safe_config(config, copy)
                configs += ['--ro-bind', str(copy), str(dest / config.relative_to(source))]
    # Later mounts win. Git metadata and the .git entry are always read-only.
    return [
        binary, *_mounts(),
        '--ro-bind' if read_only_tree else '--bind', str(tree_source), str(tree),
        *git_ro,
        *([] if read_only_tree else ['--ro-bind', str(pointer), str(pointer)]),
        *configs,  # Last: in a main checkout `.git` is the directory holding them.
        "--chdir", str(tree),
        "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
        "--setenv", "PATH", sandbox_path(), "--setenv", "HOME", SANDBOX_HOME, "--setenv", "TMPDIR", "/tmp",
        "--setenv", "LANG", os.environ.get("LANG", "C.UTF-8"), "--setenv", "GIT_OPTIONAL_LOCKS", "0",
        "--", *argv,
    ]
