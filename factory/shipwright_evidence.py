#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Commit-bound verification evidence and review-verdict validation.

Pure companion to `scripts/shipwright`: no store access, no locking, no state
machine. Every function either returns a JSON-serialisable record or raises
`EvidenceRefusal` with an operator-readable reason. The caller owns persistence
and every transition; nothing here can approve, complete or dispatch a task.

Limits this module does not paper over:
- Managed commands run candidate code under Bubblewrap (see `shipwright_security`).
  The in-process fixture seam cannot produce managed delivery evidence.
  Bubblewrap is not a resource limit or a reproducible system runtime.
- Unsandboxed, a timed-out command is killed by process group, but a grandchild
  that leaves the group can survive; `quiescent` says so.
- Redaction removes common secret shapes; it is not proof a diff is secret-free.
"""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import stat
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

from shipwright_security import git_run, preflight, sandbox_path, sandboxed, wrap

EVIDENCE_VERSION = 1
REVIEW_VERSION = 1
COMMIT_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
SEVERITIES = ("critical", "high", "medium", "low", "informational")
BLOCKING_SEVERITIES = ("critical", "high")
VERDICTS = ("APPROVED", "CHANGES_REQUESTED", "REJECTED")
MAX_COMMANDS = 8
MAX_TAIL_BYTES = 2048
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_REVIEW_BYTES = 64 * 1024
MAX_FINDINGS = 200
MAX_LIST_ITEMS = 20

# An explicitly unsandboxed run (SHIPWRIGHT_TEST_SANDBOX=none) sees this
# environment only. Sandboxed runs get a cleared environment from `wrap`.
TEST_ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "TZ", "SYSTEMROOT")

_SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
                re.S), "***"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), "***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "***"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "***"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "***"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), "***"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{12,}"), r"\1 ***"),
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:API_KEY|ACCESS_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)"
                r"[A-Z0-9_]*)\s*[:=]\s*(\"[^\"]*\"|'[^']*'|[^\s,;]+)"), r"\1=***"),
)


class EvidenceRefusal(ValueError):
    """Input or state this module must not turn into evidence."""


def redact(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def canonical(record: object) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"))


def _env() -> dict[str, str]:
    env = {key: os.environ[key] for key in TEST_ENV_ALLOW if key in os.environ}
    env.setdefault("LANG", "C.UTF-8")
    return env


def git(path: str | Path, *args: str, timeout: float = 120.0) -> bytes:
    """Run one Git read in `path`; refusal, never a guess, on any failure."""
    try:
        result = git_run(
            path, *args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EvidenceRefusal(f"cannot run git in {path}: {exc}") from None
    if result.returncode != 0:
        detail = redact(result.stderr.decode("utf-8", "replace").strip())[:400]
        raise EvidenceRefusal(f"git {' '.join(args)} failed in {path}: {detail}")
    return result.stdout


def _git_line(path: str | Path, *args: str) -> str:
    """One line of git output; empty output is legal, a missing newline is not."""
    output = git(path, *args)
    if output and not output.endswith(b"\n"):
        raise EvidenceRefusal(f"unexpected git output for {' '.join(args)} in {path}")
    return os.fsdecode(output[:-1] if output.endswith(b"\n") else output)


def _git_path(path: Path, name: str) -> Path:
    value = _git_line(path, "rev-parse", name)
    if not value:
        raise EvidenceRefusal(f"git reported no {name} for {path}")
    candidate = Path(value)
    return (path / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()


def _worktree_entries(path: Path) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for token in git(path, "worktree", "list", "--porcelain", "-z").split(b"\0"):
        if not token:
            if current:
                entries.append(current)
                current = {}
            continue
        key, _, value = token.partition(b" ")
        current[key.decode("ascii", "replace")] = os.fsdecode(value)
    if current:
        entries.append(current)
    return entries


def worktree_state(path: str | Path, expected_commit: str | None = None) -> dict:
    """Describe a clean, registered, linked worktree at an exact commit.

    Refuses the main checkout, a submodule, a detached or unregistered
    worktree, a worktree with Git operations in progress, and any uncommitted
    change - evidence must describe the commit, so a dirty tree cannot.
    """
    if not isinstance(path, (str, Path)) or not str(path):
        raise EvidenceRefusal("worktree path must be a non-empty string")
    target = Path(path).expanduser()
    if not target.is_absolute():
        raise EvidenceRefusal(f"worktree path must be absolute: {path}")
    target = target.resolve()
    if not target.is_dir():
        raise EvidenceRefusal(f"worktree {target} is not a directory")
    if _git_line(target, "rev-parse", "--show-superproject-working-tree"):
        raise EvidenceRefusal(f"{target} is inside a submodule, not a linked worktree")
    common = _git_path(target, "--git-common-dir")
    git_dir = _git_path(target, "--git-dir")
    if git_dir == common:
        raise EvidenceRefusal(f"{target} is the main checkout, not a linked worktree")
    toplevel = _git_path(target, "--show-toplevel")
    if toplevel != target:
        raise EvidenceRefusal(f"{target} is not the worktree root (root is {toplevel})")
    entry = None
    for candidate in _worktree_entries(target):
        if Path(candidate.get("worktree", "")).resolve() == target:
            entry = candidate
            break
    if entry is None:
        raise EvidenceRefusal(f"{target} is not a registered Git worktree")
    if "prunable" in entry:
        raise EvidenceRefusal(f"{target} is registered but prunable; refusing to use it")
    if "detached" in entry or not entry.get("branch", "").startswith("refs/heads/"):
        raise EvidenceRefusal(f"{target} is on a detached HEAD; evidence needs a branch")
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG",
                   "rebase-merge", "rebase-apply"):
        if (git_dir / marker).exists():
            raise EvidenceRefusal(f"{target} has a Git operation in progress ({marker})")
    branch = entry["branch"][len("refs/heads/"):]
    commit = _git_line(target, "rev-parse", "HEAD").strip()
    if not COMMIT_RE.fullmatch(commit):
        raise EvidenceRefusal(f"{target} HEAD is not a full commit SHA: {commit!r}")
    status = git(target, "status", "--porcelain", "-z", "--untracked-files=all")
    if status:
        first = redact(os.fsdecode(status.split(b"\0")[0]))[:200]
        raise EvidenceRefusal(
            f"{target} has uncommitted changes ({first}); commit them before verification"
        )
    if expected_commit is not None:
        if not isinstance(expected_commit, str) or not COMMIT_RE.fullmatch(expected_commit):
            raise EvidenceRefusal(f"expected commit must be a full lowercase SHA: {expected_commit!r}")
        if commit != expected_commit:
            raise EvidenceRefusal(
                f"{target} is at {commit}, not the expected {expected_commit}; evidence is stale"
            )
    return {"path": str(target), "branch": branch, "commit": commit,
            "git_dir": str(git_dir), "common_dir": str(common)}


def validate_scope(scope: list[str]) -> list[str]:
    """Normalise repo-relative path prefixes; refuse anything that can escape."""
    if not isinstance(scope, (list, tuple)):
        raise EvidenceRefusal("scope must be a list of repo-relative paths")
    out: list[str] = []
    for raw in scope:
        if not isinstance(raw, str) or not raw.strip():
            raise EvidenceRefusal(f"invalid scope entry: {raw!r}")
        if "\x00" in raw or "\\" in raw or raw.startswith("/") or raw.startswith("~"):
            raise EvidenceRefusal(f"scope entry is not repo-relative: {raw!r}")
        pure = PurePosixPath(raw)
        if ".." in pure.parts or "." in pure.parts:
            raise EvidenceRefusal(f"scope entry may not contain . or ..: {raw!r}")
        out.append(str(pure).rstrip("/"))
    return out


def _in_scope(path: str, scope: list[str]) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in scope)


def changed_entries(path: str | Path, start_commit: str, commit: str) -> list[dict]:
    """Every path that differs between two commits, with its Git mode."""
    for sha in (start_commit, commit):
        if not isinstance(sha, str) or not COMMIT_RE.fullmatch(sha):
            raise EvidenceRefusal(f"commit must be a full lowercase SHA: {sha!r}")
        git(path, "cat-file", "-e", f"{sha}^{{commit}}", timeout=30)
    if start_commit != commit:
        try:
            git(path, "merge-base", "--is-ancestor", start_commit, commit, timeout=30)
        except EvidenceRefusal:
            raise EvidenceRefusal(
                f"{start_commit} is not an ancestor of {commit}; refusing an unrelated diff"
            ) from None
    tokens = git(path, "diff", "--raw", "-z", "--no-renames",
                 f"{start_commit}..{commit}").split(b"\0")
    entries: list[dict] = []
    index = 0
    while index < len(tokens):
        header = tokens[index]
        index += 1
        if not header:
            continue
        if not header.startswith(b":"):
            raise EvidenceRefusal(f"unexpected git diff --raw record: {header[:40]!r}")
        fields = header[1:].decode("ascii", "replace").split()
        if len(fields) != 5:
            raise EvidenceRefusal(f"unexpected git diff --raw header: {header[:60]!r}")
        old_mode, new_mode, _, _, status_code = fields
        if index >= len(tokens):
            raise EvidenceRefusal("git diff --raw ended without a path")
        raw_path = tokens[index]
        index += 1
        name = os.fsdecode(raw_path)
        pure = PurePosixPath(name)
        if not name or name.startswith("/") or ".." in pure.parts or "\x00" in name:
            raise EvidenceRefusal(f"git reported an unsafe path: {name!r}")
        entries.append({
            "path": name,
            "status": status_code[0],
            "old_mode": old_mode,
            "new_mode": new_mode,
            "symlink": "120000" in (old_mode, new_mode),
            "submodule": "160000" in (old_mode, new_mode),
        })
    return entries


def diff_text(path: str | Path, start_commit: str, commit: str) -> dict:
    """The complete diff for review, or a refusal naming the size limit."""
    raw = git(path, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "-U3",
              f"{start_commit}..{commit}")
    limit = _diff_limit()
    if len(raw) > limit:
        raise EvidenceRefusal(
            f"diff is {len(raw)} bytes, over the {limit}-byte review limit; "
            "raise SHIPWRIGHT_MAX_DIFF_BYTES rather than reviewing a truncated diff"
        )
    try:
        text = raw.decode('utf-8')
    except UnicodeError as exc:
        raise EvidenceRefusal('review requires a UTF-8 text diff') from exc
    if re.search(r'^Binary files .* differ$', text, re.M) or redact(text) != text:
        raise EvidenceRefusal('binary or potentially secret-bearing diff cannot be sent for review')
    return {"text": text, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _diff_limit() -> int:
    raw = os.environ.get("SHIPWRIGHT_MAX_DIFF_BYTES", "")
    try:
        value = int(raw)
    except ValueError:
        return 4 * 1024 * 1024
    return value if 0 < value <= 64 * 1024 * 1024 else 4 * 1024 * 1024


def _signal_group(pid: int, sig: int) -> bool:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # Cannot rule out a surviving process group.
    return True


def _run_bounded(argv: list[str], cwd: str, timeout: float, sandbox: list[str], *, launch_guard=None) -> dict:
    """Run one test command under `sandbox`, the prefix the caller built before any test ran."""
    if not isinstance(timeout, (int, float)) or not 0 < timeout <= 24 * 3600:
        raise EvidenceRefusal(f"timeout must be between 0 and 86400 seconds: {timeout!r}")
    if sandbox and "/" not in argv[0] and not shutil.which(argv[0], path=sandbox_path()):
        raise EvidenceRefusal(f'test command not found in the sandbox: {argv[0]}')
    command = [*sandbox, *argv]
    started = time.monotonic()
    deadline = started + timeout
    code = None
    timed_out = output_limit = False
    digests = {name: hashlib.sha256() for name in ('stdout', 'stderr')}
    sizes = dict.fromkeys(digests, 0)
    tails = dict.fromkeys(digests, b'')
    with tempfile.TemporaryDirectory(prefix='shipwright-evidence-') as scratch, selectors.DefaultSelector() as ready:
        proc = None
        try:
            with launch_guard() if launch_guard is not None else nullcontext():
                proc = subprocess.Popen(command, cwd=cwd, env={**_env(), 'HOME': scratch, 'TMPDIR': scratch},
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        start_new_session=True)
        except BaseException as exc:
            if proc is not None:
                # A failed launch transaction must not leave its just-spawned child unattended.
                _signal_group(proc.pid, signal.SIGKILL)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                finally:
                    proc.stdout.close()
                    proc.stderr.close()
            if isinstance(exc, FileNotFoundError):
                raise EvidenceRefusal(f'test command not found: {argv[0]}') from None
            if isinstance(exc, OSError):
                raise EvidenceRefusal('cannot start test command') from exc
            raise
        try:
            ready.register(proc.stdout, selectors.EVENT_READ, 'stdout')
            ready.register(proc.stderr, selectors.EVENT_READ, 'stderr')
            while ready.get_map() and not output_limit:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                for key, _ in ready.select(remaining):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        ready.unregister(key.fileobj)
                        continue
                    name = key.data
                    sizes[name] += len(chunk)
                    digests[name].update(chunk)
                    tails[name] = (tails[name] + chunk)[-MAX_TAIL_BYTES:]
                    output_limit = sum(sizes.values()) > MAX_OUTPUT_BYTES
            if not output_limit:
                code = proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            # Check the whole group even if its leader exited normally. Unsandboxed, a
            # setsid child can escape the group; under Bubblewrap the sandbox's PID
            # namespace dies with its init, which --die-with-parent ties to bwrap.
            quiescent = code is not None and not _signal_group(proc.pid, 0)
            if not quiescent:
                _signal_group(proc.pid, signal.SIGKILL)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            proc.stdout.close()
            proc.stderr.close()
    result = {'argv': list(argv), 'sandbox': 'bubblewrap' if sandbox else 'none',
              'returncode': code, 'timed_out': timed_out, 'quiescent': quiescent,
              'seconds': round(time.monotonic() - started, 3), 'output_limit_reached': output_limit,
              'output_truncated': any(size > MAX_TAIL_BYTES for size in sizes.values())}
    for name in sizes:
        result.update({f'{name}_sha256': digests[name].hexdigest(), f'{name}_bytes': sizes[name],
                       f'{name}_tail': redact(tails[name].decode('utf-8', 'replace'))})
    return result


def validate_commands(tests: list) -> list[list[str]]:
    if not isinstance(tests, (list, tuple)) or not tests:
        raise EvidenceRefusal("at least one test command is required")
    if len(tests) > MAX_COMMANDS:
        raise EvidenceRefusal(f"at most {MAX_COMMANDS} test commands per verification")
    commands: list[list[str]] = []
    for command in tests:
        if not isinstance(command, (list, tuple)) or not command:
            raise EvidenceRefusal(
                f"a test command must be a non-empty argv list, never a shell string: {command!r}"
            )
        argv = []
        for argument in command:
            if not isinstance(argument, str) or not argument or "\x00" in argument:
                raise EvidenceRefusal(f"invalid test argument: {argument!r}")
            argv.append(argument)
        commands.append(argv)
    return commands


def run_tests(path: str | Path, tests: list, timeout: float = 900.0) -> list[dict]:
    """Run operator-authorised argv commands in the worktree, bounded and redacted."""
    commands = validate_commands(tests)
    cwd = str(Path(path).resolve())
    with sandboxed(preflight(), cwd) as prefix:  # SandboxUnavailable propagates before any command runs.
        return [_run_bounded(argv, cwd, timeout, prefix) for argv in commands]


def _filesystem_digest(root: Path, *, checkout=False) -> str:
    digest = hashlib.sha256()

    def identity(info):
        base = info.st_mode, info.st_uid, info.st_gid
        return (*base, info.st_mtime_ns) if checkout else base

    def visit(target):
        info = target.lstat()
        rel = target.relative_to(root).as_posix()
        digest.update(json.dumps([rel, *identity(info)], ensure_ascii=True).encode() + b'\0')
        if stat.S_ISDIR(info.st_mode):
            for child in sorted(target.iterdir()):
                if not checkout or target != root or child.name != '.git':
                    visit(child)
        elif stat.S_ISLNK(info.st_mode):
            digest.update(os.fsencode(os.readlink(target)) + b'\0')
        elif stat.S_ISREG(info.st_mode):
            with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as handle:
                opened = os.fstat(handle.fileno())
                if opened != info or not stat.S_ISREG(opened.st_mode):
                    raise EvidenceRefusal('verification input changed before hashing')
                digest.update(hashlib.file_digest(handle, 'sha256').digest())
                end = os.fstat(handle.fileno())
                if (end.st_size, end.st_mtime_ns, end.st_ctime_ns) != (
                        opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns):
                    raise EvidenceRefusal('verification input changed during hashing')
        else:
            raise EvidenceRefusal('unsupported special file in verification inputs')

    try:
        visit(root)
    except (OSError, RecursionError) as exc:
        raise EvidenceRefusal('cannot fingerprint the full verification worktree') from exc
    return digest.hexdigest()


def input_digest(path: str | Path) -> dict:
    """Fingerprint the visible worktree, including ignored entries; Git metadata is separate."""
    root = Path(path)
    status = git(root, 'status', '--porcelain', '-z', '--untracked-files=all')
    return {'sha256': _filesystem_digest(root, checkout=True), 'dirty': bool(status)}


def verify(worktree: dict, scope: list[str], tests: list, timeout: float = 900.0,
           task_id: str | None = None, *, execution: dict | None = None, launch_guard=None) -> dict:
    """Collect commit-bound evidence for one attempt. `ok` is the gate signal.

    Identity problems (wrong checkout, wrong commit, dirty tree, unsafe scope)
    raise; substantive findings (scope violations, failing or tree-mutating
    tests) are recorded so the caller can block without losing the evidence.

    `ok` is true only for a clean worktree at the exact commit, no change outside
    `scope`, and every test command exiting zero. `timeout` applies per command;
    a timed-out command is killed by process group and fails the evidence.
    """
    if execution is not None:
        from shipwright_telemetry import valid_execution
        attempt = execution.get('attempt_id', '') if isinstance(execution, dict) else ''
        if not valid_execution(execution, attempt, 'reviewer'):
            raise EvidenceRefusal('invalid verification execution identity')
    if not isinstance(worktree, dict):
        raise EvidenceRefusal("worktree must be a mapping")
    start_commit = worktree.get("start_commit")
    if not isinstance(start_commit, str) or not COMMIT_RE.fullmatch(start_commit):
        raise EvidenceRefusal(f"start_commit must be a full lowercase SHA: {start_commit!r}")
    expected_branch = worktree.get("branch")
    if expected_branch is not None and (not isinstance(expected_branch, str) or not expected_branch):
        raise EvidenceRefusal(f"branch must be a non-empty string: {expected_branch!r}")
    state = worktree_state(worktree.get("path"), expected_commit=worktree.get("commit"))
    if expected_branch is not None and state["branch"] != expected_branch:
        raise EvidenceRefusal(
            f"worktree branch is {state['branch']}, not the expected {expected_branch}"
        )
    path = state["path"]
    sandbox = preflight()  # Refuse before any test runs, not partway through.
    commit = state["commit"]
    scope = validate_scope(scope)
    commands = validate_commands(tests)
    entries = changed_entries(path, start_commit, commit)
    violations = [entry for entry in entries if not _in_scope(entry["path"], scope)]
    diff = diff_text(path, start_commit, commit)
    unsafe_types = any(entry['symlink'] or entry['submodule'] for entry in entries)
    command_identity = input_digest(path)
    if command_identity["dirty"]:
        raise EvidenceRefusal("worktree is not clean at the authorized commit")
    results = []
    inputs_modified_by = None
    if entries and not violations and not unsafe_types:
        with tempfile.TemporaryDirectory(prefix='shipwright-inputs-') as directory:
            snapshot = Path(directory)
            prefix = wrap(sandbox, path, [], snapshot, read_only_tree=True)
            snapshot_sha256 = None
            if sandbox:
                if _filesystem_digest(snapshot / 'tree', checkout=True) != command_identity['sha256']:
                    raise EvidenceRefusal('materialized checkout does not match verification inputs')
                snapshot_sha256 = _filesystem_digest(snapshot)
            deadline = time.monotonic() + timeout
            for index, argv in enumerate(commands):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                # A command may only start from the exact authorized inputs; nothing an
                # earlier command changed can become the next command's input.
                if input_digest(path)["sha256"] != command_identity["sha256"]:
                    inputs_modified_by = index
                    break
                result = _run_bounded(argv, path, remaining, prefix, launch_guard=launch_guard)
                result['inputs_sha256'] = command_identity['sha256']
                if sandbox:
                    result['snapshot_sha256'] = snapshot_sha256
                    result['runtime'] = {'sandbox': sandbox, 'kernel': os.uname().release,
                                         'executable': argv[0], 'toolchain': 'host-mounts-not-fingerprinted'}
                result['inputs_unchanged'] = (input_digest(path)['sha256'] == command_identity['sha256']
                                              and (not sandbox or snapshot_sha256 == _filesystem_digest(snapshot)))
                results.append(result)
                if not result["inputs_unchanged"]:
                    inputs_modified_by = index
                    break
                if result['returncode'] != 0 or not result['quiescent']:
                    break
    clean_after = input_digest(path)["sha256"] == command_identity["sha256"]
    tests_ok = len(results) == len(commands) and all(
        result['returncode'] == 0 and result['quiescent'] for result in results)
    evidence = {
        "evidence_version": EVIDENCE_VERSION,
        "created": now(),
        "sandbox": "bubblewrap" if sandbox else "none",
        # Readiness and delivery both recheck this; an unsandboxed run never delivers.
        "delivery_eligible": bool(sandbox),
        "task_id": task_id,
        "worktree": {"path": path, "branch": state["branch"], "git_dir": state["git_dir"]},
        "start_commit": start_commit,
        "commit": commit,
        "branch": state["branch"],
        "scope": scope,
        "changed_files": entries,
        "scope_violations": [entry["path"] for entry in violations],
        "diff_sha256": diff["sha256"],
        "diff_bytes": diff["bytes"],
        "tests": results,
        "tests_ok": tests_ok,
        "input_sha256": command_identity["sha256"],
        "inputs_modified_by": inputs_modified_by,
        "clean_before": True,
        "clean_after": clean_after,
        "ok": bool(tests_ok and not violations and clean_after and inputs_modified_by is None),
        "limitations": [
            ("test commands ran under Bubblewrap as this user: no network, read-only system "
             "and Git metadata, private HOME and TMPDIR, but no CPU, memory, process or disk limits")
            if sandbox else
            "in-process fixture backend only; no managed verification or delivery evidence",
            'candidate and Git bytes are materialized separately from the checkout; host toolchain mounts are live',
            "redaction covers common secret shapes only; it does not prove a diff is clean",
        ],
    }
    if unsafe_types:
        evidence['limitations'].append('changed symlinks or submodules are not supported')
    if not clean_after or inputs_modified_by is not None:
        evidence["tests_modified_tracked_files"] = True
        evidence["limitations"].append(
            "a test command changed the candidate inputs; later commands did not run and the "
            "evidence no longer binds the tested tree"
        )
    if any(result["timed_out"] for result in results):
        evidence["limitations"].append(
            "a timed-out command was killed by process group; a detached child may survive"
        )
    if execution is not None:
        evidence['execution'] = execution
    evidence["evidence_id"] = evidence_id(evidence)
    return evidence


def evidence_id(evidence: dict) -> str:
    """Stable ID: the same commit, scope and test outcomes always hash alike."""
    material = {
        "evidence_version": evidence.get("evidence_version"),
        "task_id": evidence.get("task_id"),
        "worktree": (evidence.get("worktree") or {}).get("path"),
        "branch": evidence.get("branch"),
        "start_commit": evidence.get("start_commit"),
        "commit": evidence.get("commit"),
        "scope": evidence.get("scope"),
        "changed_files": [entry.get("path") for entry in evidence.get("changed_files") or []],
        "diff_sha256": evidence.get("diff_sha256"),
        "tests": [
            {key: result.get(key) for key in ("argv", "returncode", "timed_out",
                                             "stdout_sha256", "stderr_sha256", "inputs_sha256",
                                             "snapshot_sha256", "runtime")}
            for result in evidence.get("tests") or []
        ],
        "ok": evidence.get("ok"),
    }
    if "sandbox" in evidence:  # Absent from evidence written before sandboxing.
        material["sandbox"] = evidence["sandbox"]
    if 'execution' in evidence:
        material['execution'] = evidence['execution']
    return "EV-" + hashlib.sha256(canonical(material).encode("utf-8")).hexdigest()[:24]


def _pairs(pairs: list[tuple[str, object]]) -> dict:
    seen: dict = {}
    for key, value in pairs:
        if key in seen:
            raise EvidenceRefusal(f"duplicate key in review JSON: {key}")
        seen[key] = value
    return seen


def _review_text(value: object, name: str, limit: int = 2000) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise EvidenceRefusal(f"review {name} must be non-empty text")
    if len(value) > limit:
        raise EvidenceRefusal(f"review {name} exceeds {limit} characters")
    return value


def _review_list(value: object, name: str) -> list[str]:
    if not isinstance(value, list):
        raise EvidenceRefusal(f"review {name} must be a list")
    if len(value) > MAX_LIST_ITEMS:
        raise EvidenceRefusal(f"review {name} has more than {MAX_LIST_ITEMS} items")
    return [_review_text(item, f"{name} item") for item in value]


def _review_finding(raw: object, index: int) -> dict:
    if not isinstance(raw, dict):
        raise EvidenceRefusal(f"review finding {index} must be an object")
    unknown = set(raw) - {"severity", "summary", "file", "line", "fix", "reproduction"}
    if unknown:
        raise EvidenceRefusal(f"review finding {index} has unknown keys: {sorted(unknown)}")
    severity = raw.get("severity")
    if not isinstance(severity, str) or severity not in SEVERITIES:
        raise EvidenceRefusal(f"review finding {index} has invalid severity: {severity!r}")
    finding = {"severity": severity, "summary": _review_text(raw.get("summary"), "finding summary")}
    for optional in ('fix', 'reproduction'):
        if raw.get(optional) not in (None, ''):
            finding[optional] = _review_text(raw[optional], optional)
    if raw.get('file') not in (None, ''):
        name = raw["file"]
        if not isinstance(name, str) or not name or name.startswith("/") or ".." in PurePosixPath(name).parts:
            raise EvidenceRefusal(f"review finding {index} file is not repo-relative: {name!r}")
        finding["file"] = name
    if raw.get('line') is not None:
        line = raw['line']
        if type(line) is not int or line < 1:
            raise EvidenceRefusal(f"review finding {index} line must be a positive integer")
        finding["line"] = line
    return finding


def parse_review(text: str, expected_commit: str, author_id: str,
                 reviewer_id: str | None = None, medium_exception: bool = False) -> dict:
    """Validate one reviewer verdict against the exact commit under review.

    The verdict must be a JSON object with the full schema, naming the commit
    it reviewed. Approval requires a matching commit, a reviewer distinct from
    the author, an explicit APPROVED verdict and no blocking finding. An empty,
    malformed, speculative or differently-committed review is refused, never
    interpreted as approval.
    """
    if not isinstance(text, str) or not text.strip():
        raise EvidenceRefusal("review response is empty; an empty review is not an approval")
    if len(text.encode("utf-8")) > MAX_REVIEW_BYTES:
        raise EvidenceRefusal(f"review response exceeds {MAX_REVIEW_BYTES} bytes")
    if not isinstance(expected_commit, str) or not COMMIT_RE.fullmatch(expected_commit):
        raise EvidenceRefusal(f"expected commit must be a full lowercase SHA: {expected_commit!r}")
    if not isinstance(author_id, str) or not author_id.strip():
        raise EvidenceRefusal("author identity is required to check reviewer independence")
    body = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", body, re.S)
    if fenced:
        body = fenced.group(1).strip()
    start = body.find("{")
    if start < 0:
        raise EvidenceRefusal("review response contains no JSON object")
    try:
        record, end = json.JSONDecoder(object_pairs_hook=_pairs).raw_decode(body[start:])
    except json.JSONDecodeError as exc:
        raise EvidenceRefusal(f"review JSON is invalid: {exc.msg}") from None
    remainder = body[start + end:].strip()
    # A closing fence is formatting; anything else after the object is untrusted
    # prose trying to ride along with the verdict.
    if remainder and remainder not in ("```", "~~~"):
        raise EvidenceRefusal("review JSON must end the response, not be a prefix of it")
    if not isinstance(record, dict):
        raise EvidenceRefusal("review response must be a JSON object")
    required = {"schema_version", "verdict", "commit", "findings", "residual_risks", "test_gaps"}
    unknown = set(record) - required - {"reviewer", "summary", "evidence_id"}
    if unknown:
        raise EvidenceRefusal(f"review has unknown keys: {sorted(unknown)}")
    missing = required - set(record)
    if missing:
        raise EvidenceRefusal(f"review is missing required keys: {sorted(missing)}")
    if type(record["schema_version"]) is not int or record["schema_version"] != REVIEW_VERSION:
        raise EvidenceRefusal(f"unsupported review schema_version: {record['schema_version']!r}")
    verdict = record["verdict"]
    if not isinstance(verdict, str) or verdict not in VERDICTS:
        raise EvidenceRefusal(f"invalid review verdict: {verdict!r}")
    commit = record["commit"]
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        raise EvidenceRefusal(f"review commit must be a full lowercase SHA: {commit!r}")
    if commit != expected_commit:
        raise EvidenceRefusal(
            f"review refers to {commit}, not the commit under review {expected_commit}; "
            "the verdict is stale"
        )
    claimed = record.get("reviewer")
    if reviewer_id == author_id:
        raise EvidenceRefusal('the authoring worker cannot be its own reviewer')
    if claimed is not None:
        if not isinstance(claimed, str) or not claimed.strip():
            raise EvidenceRefusal("review reviewer must be a non-empty identity")
        if reviewer_id is not None and claimed != reviewer_id:
            raise EvidenceRefusal(
                f"review claims reviewer {claimed!r} but the reserved review execution is "
                f"{reviewer_id!r}"
            )
        if claimed == author_id:
            raise EvidenceRefusal("the authoring worker cannot be its own reviewer")
    elif reviewer_id is not None:
        record["reviewer"] = reviewer_id
    findings_raw = record["findings"]
    if not isinstance(findings_raw, list):
        raise EvidenceRefusal("review findings must be a list")
    if len(findings_raw) > MAX_FINDINGS:
        raise EvidenceRefusal(f"review has more than {MAX_FINDINGS} findings")
    findings = [_review_finding(raw, index) for index, raw in enumerate(findings_raw)]
    blocking = [finding for finding in findings if finding["severity"] in BLOCKING_SEVERITIES]
    medium = [finding for finding in findings if finding["severity"] == "medium"]
    if medium and not medium_exception:
        blocking = blocking + medium
    evidence_id_value = record.get("evidence_id")
    if evidence_id_value is not None and (
        not isinstance(evidence_id_value, str) or not re.fullmatch(r"EV-[0-9a-f]{24}", evidence_id_value)
    ):
        raise EvidenceRefusal(f"review evidence_id is malformed: {evidence_id_value!r}")
    result = {
        "review_version": REVIEW_VERSION,
        "verdict": verdict,
        "commit": commit,
        "reviewer": record.get("reviewer"),
        "evidence_id": evidence_id_value,
        "findings": findings,
        "blocking": blocking,
        "medium_exception_applied": bool(medium and medium_exception),
        "residual_risks": _review_list(record["residual_risks"], "residual_risks"),
        "test_gaps": _review_list(record["test_gaps"], "test_gaps"),
        "summary": _review_text(record["summary"], "summary") if "summary" in record else None,
        "approved": verdict == "APPROVED" and not blocking,
        "parsed": now(),
    }
    return result


def recheck(evidence: dict, expected_commit: str | None = None) -> dict:
    """Re-derive the evidence from Git now; say stale when anything moved."""
    problems: list[str] = []
    if not isinstance(evidence, dict) or evidence.get("evidence_version") != EVIDENCE_VERSION:
        return {"current": False, "stale_reasons": ["evidence is not version 1"]}
    if evidence.get("sandbox") != "bubblewrap":
        problems.append(
            f"evidence records {evidence.get('sandbox')!r} containment, not the required bubblewrap")
    commit = evidence.get("commit")
    start_commit = evidence.get("start_commit")
    if expected_commit is not None and commit != expected_commit:
        problems.append(f"evidence commit {commit} is not the expected {expected_commit}")
    worktree = evidence.get("worktree") or {}
    try:
        state = worktree_state(worktree.get("path"), expected_commit=commit)
        if state["branch"] != evidence.get("branch"):
            problems.append(
                f"branch is {state['branch']}, evidence says {evidence.get('branch')}"
            )
        entries = changed_entries(state["path"], start_commit, state["commit"])
        if [entry["path"] for entry in entries] != [
            entry.get("path") for entry in evidence.get("changed_files") or []
        ]:
            problems.append("the changed-file list no longer matches the evidence")
        if diff_text(state["path"], start_commit, state["commit"])["sha256"] != evidence.get("diff_sha256"):
            problems.append("the diff no longer matches the evidence")
    except (EvidenceRefusal, ValueError, TypeError) as exc:
        problems.append(str(exc))
    return {"current": not problems, "stale_reasons": problems}


def delivery_gate(evidence: dict, review: dict, expected_commit: str,
                  medium_exception: bool = False) -> dict:
    """Everything the delivery gate must be true of, or the reasons it is not."""
    problems: list[str] = []
    if expected_commit is not None and not (
        isinstance(expected_commit, str) and COMMIT_RE.fullmatch(expected_commit)
    ):
        raise EvidenceRefusal(f"expected commit must be a full lowercase SHA: {expected_commit!r}")
    evidence = evidence if isinstance(evidence, dict) else {}
    review = review if isinstance(review, dict) else {}
    if not evidence.get("ok"):
        problems.append("verification evidence is missing or not ok")
    if evidence.get("sandbox") != "bubblewrap" or evidence.get("delivery_eligible") is not True:
        problems.append(
            f"evidence records {evidence.get('sandbox')!r} containment; delivery needs bubblewrap")
    if evidence.get("inputs_modified_by") is not None or evidence.get("clean_after") is not True:
        problems.append("a test command changed the candidate inputs it was verifying")
    if evidence.get("commit") != expected_commit:
        problems.append(f"evidence is for {evidence.get('commit')}, not {expected_commit}")
    if not review.get("approved"):
        problems.append("independent review is missing or not approved")
    if review.get("commit") != expected_commit:
        problems.append(f"review is for {review.get('commit')}, not {expected_commit}")
    review_evidence = review.get("evidence_id")
    if review_evidence and review_evidence != evidence.get("evidence_id"):
        problems.append("review verified different evidence than the evidence supplied")
    medium = [finding for finding in review.get("findings") or []
              if finding.get("severity") == "medium"]
    if medium and not medium_exception:
        problems.append("medium findings remain unresolved without a recorded exception")
    problems.extend(recheck(evidence, expected_commit=expected_commit)["stale_reasons"])
    return {"ready": not problems, "problems": problems, "evidence_id": evidence.get("evidence_id"),
            "commit": expected_commit}


if __name__ == "__main__":
    sys.exit("shipwright_evidence is a library for scripts/shipwright; it has no CLI")
