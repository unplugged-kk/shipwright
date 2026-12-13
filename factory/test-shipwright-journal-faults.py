#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Deterministic fault injection for the shipwright journal.

Some failure paths cannot be reached by arranging the filesystem: on POSIX,
deleting a directory entry and renaming over one need the same permission, so
"the journal was applied but could not be removed" has no natural trigger. This
imports `scripts/shipwright` and injects the fault in-process, so the real code
path still runs.

Usage: test-shipwright-journal-faults.py <path-to-shipwright> <scratch-dir>
"""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import sys
import tempfile
from importlib.machinery import SourceFileLoader


def load(cli):
    loader = SourceFileLoader("shipwright_under_test", cli)
    spec = importlib.util.spec_from_file_location("shipwright_under_test", cli, loader=loader)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(module, argv):
    module.sys.argv = ["shipwright", *argv]
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            module.main()
        except SystemExit as exc:
            code = 0 if exc.code is None else exc.code
    return code, out.getvalue(), err.getvalue()


def read_rows(path):
    with open(path, encoding="utf-8") as handle:
        return [line.rstrip("\n").split("\t") for line in handle if line.strip()]


def unlink_after_apply(module, scratch):
    """Applied batch, journal cannot be removed: succeed, warn, self-heal later."""
    store = os.path.join(scratch, "store")
    os.environ["SHIPWRIGHT_STORE"] = store
    module.os.environ["SHIPWRIGHT_STORE"] = store
    run(module, ["init"])
    run(module, ["task", "create", "probe", "--id", "t1"])

    real_unlink = module.os.unlink

    def failing_unlink(path, *args, **kwargs):
        if str(path).endswith(".commit"):
            raise OSError(13, "Permission denied")
        return real_unlink(path, *args, **kwargs)

    module.os.unlink = failing_unlink
    try:
        code, out, err = run(module, ["task", "set", "t1", "TRIAGED"])
    finally:
        module.os.unlink = real_unlink

    problems = []
    if code != 0:
        problems.append(f"exit was {code}, expected 0 (the batch was applied)")
    if "batch applied" not in err:
        problems.append(f"no warning that the batch was applied: {err.strip()!r}")
    if "no store file was changed" in err:
        problems.append(f"still claims nothing changed: {err.strip()!r}")
    if "Traceback" in err:
        problems.append("traced back")
    if "TRIAGED" not in out:
        problems.append(f"the applied change was not reported: {out.strip()!r}")
    if not os.path.exists(os.path.join(store, ".commit")):
        problems.append("journal was not kept")
    states = [row[1] for row in read_rows(os.path.join(store, "tasks.tsv"))[1:]]
    if states != ["TRIAGED"]:
        problems.append(f"the applied batch was not persisted: {states}")

    # The leftover journal must be harmless and cleaned up by the next command.
    module.os.environ["SHIPWRIGHT_STORE"] = store
    code, out, err = run(module, ["status"])
    if code != 0:
        problems.append(f"next command failed with the leftover journal: exit {code} {err.strip()!r}")
    if "Traceback" in err:
        problems.append("leftover journal traced back on the next command")
    if os.path.exists(os.path.join(store, ".commit")):
        problems.append("leftover journal was not cleared by the next command")
    states = [row[1] for row in read_rows(os.path.join(store, "tasks.tsv"))[1:]]
    if states != ["TRIAGED"]:
        problems.append(f"replay altered committed data: {states}")
    return problems


def stale_later_table(module, scratch):
    """A stale journal must be refused before any table is written."""
    store = os.path.join(scratch, "stale")
    module.os.environ["SHIPWRIGHT_STORE"] = store
    run(module, ["init"])
    run(module, ["task", "create", "t1", "--id", "t1"])
    for state in ("TRIAGED", "PLANNED", "APPROVAL_PENDING"):
        run(module, ["task", "set", "t1", state])

    tasks_path = os.path.join(store, "tasks.tsv")
    gates_path = os.path.join(store, "gates.tsv")
    before_tasks, before_gates = open(tasks_path, "rb").read(), open(gates_path, "rb").read()
    old_tasks = before_tasks.decode()
    old_gates = before_gates.decode()
    # Someone else resolves the gate after this journal was written.
    with open(gates_path, "w", encoding="utf-8") as handle:
        handle.write(old_gates.replace("\topen\t", "\tresolved\t"))
    new_tasks = old_tasks.replace("\tAPPROVAL_PENDING\t", "\tAPPROVED\t")

    def digest(text):
        return hashlib.sha256(text.encode()).hexdigest()

    import json

    with open(os.path.join(store, ".commit"), "w", encoding="utf-8") as handle:
        json.dump(
            {
                "version": 2,
                "ts": "test",
                "files": {
                    # Valid, and listed first, so a lazy apply would write it.
                    "tasks.tsv": {"sha256": digest(new_tasks), "from": digest(old_tasks), "text": new_tasks},
                    # Stale: this is not what the journal claims it saw.
                    "gates.tsv": {"sha256": digest(old_gates), "from": "0" * 64, "text": old_gates},
                },
            },
            handle,
        )

    tasks_before_call = open(tasks_path, "rb").read()
    code, out, err = run(module, ["status"])
    problems = []
    if code == 0:
        problems.append("a stale journal was accepted")
    if "has changed since journal" not in err:
        problems.append(f"stale refusal message unclear: {err.strip()!r}")
    if "Traceback" in err:
        problems.append("stale refusal traced back")
    if open(tasks_path, "rb").read() != tasks_before_call:
        problems.append("a table was written before the stale table was noticed")
    if not os.path.exists(os.path.join(store, ".commit")):
        problems.append("journal was dropped despite being refused")
    return problems


def dangling_commit_symlink(module, scratch):
    """`.commit` resolving to nothing is not "no journal": refuse, never replace it."""
    store = os.path.join(scratch, "dangling")
    module.os.environ["SHIPWRIGHT_STORE"] = store
    run(module, ["init"])
    run(module, ["task", "create", "t1", "--id", "t1"])
    link = os.path.join(store, ".commit")
    target = os.path.join(scratch, "nowhere")
    os.symlink(target, link)
    # Path.exists() is False for a dangling link, which is how this used to slip past.
    if os.path.exists(link):
        return ["the fixture is not a dangling symlink"]

    problems = []
    for label, argv in (("read", ["status"]), ("write", ["task", "create", "t2", "--id", "t2"])):
        code, out, err = run(module, argv)
        if code == 0:
            problems.append(f"{label} accepted a dangling .commit symlink")
        if "Traceback" in err:
            problems.append(f"{label} traced back")
        if not os.path.islink(link):
            problems.append(f"{label} replaced the .commit symlink")
        if os.path.exists(target):
            problems.append(f"{label} created the symlink target")
        if not os.path.islink(link):
            os.symlink(target, link)
    rows = [row[0] for row in read_rows(os.path.join(store, "tasks.tsv"))[1:]]
    if "t2" in rows:
        problems.append(f"the refused write still landed: {rows}")
    os.unlink(link)
    return problems


READ_COMMANDS = (["status"], ["report"], ["task", "list"], ["task", "show", "t1"])
# Every read command must refuse every hazard on every table, whether or not that
# command happens to parse the table: a store with one swapped file is not healthy.
TABLES_UNDER_TEST = ("tasks.tsv", "gates.tsv", "events.tsv")
MARKER = "EXTERNAL-SECRET"


def _break_table(store, table, hazard, scratch):
    """Replace a table with the given hazard; return the path of the real file."""
    path = os.path.join(store, table)
    real = os.path.join(scratch, f"{table}.{hazard}.real")
    os.rename(path, real)
    if hazard == "missing":
        # Renamed away and nothing put back in its place: a plain missing table.
        return real
    if hazard == "external-symlink":
        target = os.path.join(scratch, "outside.tsv")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(f"id\tstate\ttitle\tupdated\tevidence\tnote\nT999\tCREATED\t{MARKER}\tnow\t\t\n")
        os.symlink(target, path)
    elif hazard == "dangling-symlink":
        os.symlink(os.path.join(scratch, "no-such-file.tsv"), path)
    elif hazard == "internal-symlink":
        other = "gates.tsv" if table != "gates.tsv" else "tasks.tsv"
        os.symlink(os.path.join(store, other), path)
    elif hazard == "hardlink":
        os.link(real, path)
    return real


def _restore_table(store, table, hazard, real):
    path = os.path.join(store, table)
    if hazard == "missing":
        if not os.path.exists(path):
            os.rename(real, path)
        return
    if os.path.islink(path) or (hazard == "hardlink" and os.path.exists(path)):
        os.remove(path)
    if not os.path.exists(path):
        os.rename(real, path)


def table_reads_guarded(module, scratch):
    """A table that is a link, or hard-linked, must never be read through."""
    store = tempfile.mkdtemp(prefix="reads-", dir=scratch)
    module.os.environ["SHIPWRIGHT_STORE"] = store
    code, out, err = run(module, ["init"])
    assert code == 0, f"init failed in table_reads_guarded: {err.strip()!r}"
    run(module, ["task", "create", "t1", "--id", "t1"])
    problems = []
    hazards = (
        "external-symlink",
        "dangling-symlink",
        "internal-symlink",
        "hardlink",
        "missing",
    )
    for table in TABLES_UNDER_TEST:
        for hazard in hazards:
            for command in READ_COMMANDS:
                real = _break_table(store, table, hazard, scratch)
                try:
                    code, out, err = run(module, command)
                    still_link = os.path.islink(os.path.join(store, table))
                finally:
                    _restore_table(store, table, hazard, real)
                label = f"{' '.join(command)} with a {hazard} {table}"
                if code == 0:
                    problems.append(f"{label} was accepted")
                if MARKER in out or MARKER in err:
                    problems.append(f"{label} read data from outside the store")
                if "Traceback" in err:
                    problems.append(f"{label} produced a traceback instead of a message")
                if hazard in ("external-symlink", "dangling-symlink", "internal-symlink") and not still_link:
                    problems.append(f"{label} replaced or removed the link")
        for command in READ_COMMANDS:
            code, out, err = run(module, command)
            if code != 0:
                problems.append(
                    f"{' '.join(command)} failed on a regular {table}: {err.strip()!r}"
                )
    return problems


def committed_batch_refusal(module, scratch):
    """A batch refused after the journal landed must not read as 'nothing happened'."""
    store = tempfile.mkdtemp(prefix="batch-", dir=scratch)
    module.os.environ["SHIPWRIGHT_STORE"] = store
    run(module, ["init"])
    run(module, ["task", "create", "t1", "--id", "t1"])
    for state in ("TRIAGED", "PLANNED", "APPROVAL_PENDING"):
        run(module, ["task", "set", "t1", state])

    real_atomic = module.atomic_write
    fired = {"value": False}

    def racing_atomic(target, text):
        real_atomic(target, text)
        if str(target).endswith(".commit") and not fired["value"]:
            fired["value"] = True
            # A non-cooperating writer changes a table the journal already covers,
            # after the decision point and before _apply preflights it.
            with open(os.path.join(store, "gates.tsv"), "a", encoding="utf-8") as handle:
                handle.write("external\twriter\trow\n")

    module.atomic_write = racing_atomic
    try:
        code, out, err = run(module, ["approve", "t1", "--answer", "yes"])
    finally:
        module.atomic_write = real_atomic

    problems = []
    if code == 0:
        problems.append("a batch that could not be applied reported success")
    if out.strip():
        problems.append(f"a refused batch printed success output: {out.strip()!r}")
    if "batch is committed" not in err:
        problems.append(f"refusal did not say the batch was committed: {err.strip()!r}")
    if "was not applied" not in err:
        problems.append("refusal did not say the batch was not applied")
    if "no store file was changed" in err:
        problems.append("refusal claimed the store was untouched after the journal landed")
    if "queued" in err:
        problems.append("a stale refusal was described as an ordinary queued retry")
    if not os.path.exists(os.path.join(store, ".commit")):
        problems.append("the refused batch did not keep its journal")
    return problems


def symlinked_table(module, scratch):
    """A table that is a symlink would be silently replaced; refuse instead."""
    store = os.path.join(scratch, "symtable")
    module.os.environ["SHIPWRIGHT_STORE"] = store
    run(module, ["init"])
    run(module, ["task", "create", "t1", "--id", "t1"])
    real = os.path.join(store, "tasks.real")
    table = os.path.join(store, "tasks.tsv")
    os.rename(table, real)
    os.symlink(real, table)
    code, out, err = run(module, ["task", "create", "t2", "--id", "t2"])
    problems = []
    if code == 0:
        problems.append("a write replaced a symlinked table")
    if "is a symbolic link" not in err:
        problems.append(f"refusal message unclear: {err.strip()!r}")
    if not os.path.islink(table):
        problems.append("the table symlink was destroyed")
    rows = [row[0] for row in read_rows(real)[1:]]
    if "t2" in rows:
        problems.append(f"the refused write still landed: {rows}")
    return problems


def surrogate_input(module, scratch):
    store = os.path.join(scratch, "surrogate-input")
    module.os.environ["SHIPWRIGHT_STORE"] = store
    run(module, ["init"])
    try:
        code, out, err = run(module, ["task", "create", "bad\udcff", "--id", "sur"])
    except UnicodeEncodeError:
        return ["surrogate input raised UnicodeEncodeError"]
    if code == 0 or "invalid Unicode" not in err or os.path.lexists(os.path.join(store, ".commit")):
        return [f"surrogate input not safely refused: {code}, {err!r}"]
    return []


def large_tsv_field(module, scratch):
    store = os.path.join(scratch, "large-field")
    module.os.environ["SHIPWRIGHT_STORE"] = store
    run(module, ["init"])
    code, _, err = run(module, ["task", "create", "x" * 200000, "--id", "big"])
    if code:
        return [f"large field creation failed: {err!r}"]
    try:
        code, out, err = run(module, ["task", "list"])
    except module.csv.Error as exc:
        return [f"large field could not be read: {exc}"]
    return [] if code == 0 and "big" in out else [f"large field lost: {code} {err!r}"]


def oversized_journal(module, scratch):
    store = os.path.join(scratch, "oversized")
    module.os.environ["SHIPWRIGHT_STORE"] = store
    run(module, ["init"])
    journal = os.path.join(store, ".commit")
    old_limit = getattr(module, "MAX_JOURNAL_BYTES", None)
    module.MAX_JOURNAL_BYTES = 64
    problems = []
    try:
        code, out, err = run(module, ["task", "create", "t1", "--id", "t1"])
        if code == 0 or os.path.lexists(journal):
            problems.append(f"oversized batch committed: {code} {err!r}")
        with open(journal, "wb") as handle:
            handle.write(b" " * 65)
        code, out, err = run(module, ["status"])
        if code == 0 or "too large" not in err or not os.path.exists(journal):
            problems.append(f"oversized journal not specifically refused: {code} {err!r}")
    finally:
        if old_limit is None:
            del module.MAX_JOURNAL_BYTES
        else:
            module.MAX_JOURNAL_BYTES = old_limit
    return problems


def malformed_journal_schema(module, scratch):
    store = os.path.join(scratch, "schema")
    module.os.environ["SHIPWRIGHT_STORE"] = store
    run(module, ["init"])
    journal = os.path.join(store, ".commit")
    problems = []
    with open(os.path.join(store, "tasks.tsv"), encoding="utf-8") as handle:
        current = handle.read()
    entry = {"text": current, "sha256": module.sha256_text(current), "from": "bad"}
    valid = json.dumps({"version": module.JOURNAL_VERSION, "files": {"tasks.tsv": entry}})
    version = f'"version": {module.JOURNAL_VERSION}'
    surrogate = json.dumps({"version": module.JOURNAL_VERSION, "files": {
        "tasks.tsv": {"text": "\ud800", "sha256": "0" * 64, "from": None}
    }})
    payloads = ((valid.replace(version, f'{version}, {version}'), "duplicate"),
                (valid, "prior"), ("[" * 2000 + "]" * 2000, "journal"),
                (surrogate, "journal"))
    for raw, expected in payloads:
        with open(journal, "w", encoding="utf-8") as handle:
            handle.write(raw)
        code, out, err = run(module, ["status"])
        if code == 0 or not os.path.exists(journal) or "Traceback" in err or expected not in err:
            problems.append(f"malformed journal accepted: {raw!r} ({code}, {err!r})")
    return problems


def external_edit_before_commit(module, scratch):
    store = os.path.join(scratch, "external-edit")
    module.os.environ["SHIPWRIGHT_STORE"] = store
    run(module, ["init"])
    run(module, ["task", "create", "t1", "--id", "t1"])
    path = os.path.join(store, "tasks.tsv")
    original_commit = module.Store._commit
    marker = "EXTERNAL-EDIT"

    def concurrent_edit(instance):
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(marker + "\n")
        return original_commit(instance)

    module.Store._commit = concurrent_edit
    try:
        code, out, err = run(module, ["task", "set", "t1", "TRIAGED"])
    finally:
        module.Store._commit = original_commit
    with open(path, encoding="utf-8") as handle:
        preserved = marker in handle.read()
    if code == 0 or not preserved or os.path.exists(os.path.join(store, ".commit")):
        return [f"external edit not refused before commit: rc={code}, preserved={preserved}, stderr={err!r}"]
    return []


def malformed_inputs_and_init(module, scratch):
    problems = []
    for case in ("journal-utf8", "table-utf8", "init-symlink"):
        store = os.path.join(scratch, case)
        module.os.environ["SHIPWRIGHT_STORE"] = store
        run(module, ["init"])
        path = os.path.join(store, ".commit" if case == "journal-utf8" else "tasks.tsv")
        if case == "init-symlink":
            os.unlink(path)
            os.symlink(os.path.join(store, "gates.tsv"), path)
        else:
            with open(path, "wb") as handle:
                handle.write(b"\xff\xfe")
        expected = {"journal-utf8": "unreadable", "table-utf8": "UTF-8", "init-symlink": "symbolic link"}[case]
        try:
            code, out, err = run(module, ["init"] if case == "init-symlink" else ["status"])
            if code == 0 or expected not in err:
                problems.append(f"{case}: unexpected result {code}: {out!r} {err!r}")
            if case == "init-symlink" and not os.path.islink(path):
                problems.append("init replaced unsafe symlink")
            if case == "journal-utf8" and not os.path.exists(path):
                problems.append("corrupt journal was removed")
        except (UnicodeError, OSError) as exc:
            problems.append(f"{case}: unhandled {type(exc).__name__}")
    return problems


def no_nofollow_fails_closed(module, scratch):
    """Without O_NOFOLLOW, never open even a normal-looking table."""
    table = os.path.join(scratch, "no-nofollow.tsv")
    with open(table, "w", encoding="utf-8") as handle:
        handle.write("test\n")
    had_flag = hasattr(module.os, "O_NOFOLLOW")
    flag = getattr(module.os, "O_NOFOLLOW", None)
    if had_flag:
        del module.os.O_NOFOLLOW
    problems = []
    try:
        try:
            module.read_table(module.Path(table))
            problems.append("table accepted without O_NOFOLLOW")
        except module.StoreRefusal:
            pass
        store = module.Store(module.Path(scratch))
        for label, action in (("lock", lambda: store._open_lock(False)),
                              ("journal", store._read_journal)):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                try:
                    action()
                    problems.append(f"{label} accepted without O_NOFOLLOW")
                except SystemExit:
                    if "O_NOFOLLOW" not in err.getvalue():
                        problems.append(f"{label} refused for wrong reason: {err.getvalue()}")
        return problems
    finally:
        if had_flag:
            module.os.O_NOFOLLOW = flag


def directory_sync_failure(module, scratch):
    """A failed directory open after journal rename must not report no commit."""
    store = os.path.realpath(os.path.join(scratch, "directory-sync"))
    module.os.environ["SHIPWRIGHT_STORE"] = store
    run(module, ["init"])
    run(module, ["task", "create", "t1", "--id", "t1"])
    real_open = module.os.open
    injected = []

    def failing_open(path, flags, *args, **kwargs):
        if str(path) == store and os.path.exists(os.path.join(store, ".commit")):
            injected.append(True)
            raise OSError(13, "Permission denied")
        return real_open(path, flags, *args, **kwargs)

    module.os.open = failing_open
    try:
        code, out, err = run(module, ["task", "set", "t1", "TRIAGED"])
    finally:
        module.os.open = real_open
    problems = []
    if not injected:
        problems.append("directory-open fault injection did not fire")
    if code != 0 or "TRIAGED" not in out:
        problems.append(f"directory sync failure misreported committed change: {code} {err!r}")
    if "no store file was changed" in err:
        problems.append("reported no commit after journal rename")
    return problems


def main():
    if len(sys.argv) != 3:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    cli, scratch = sys.argv[1], sys.argv[2]
    module = load(cli)
    failures = 0
    for name, scenario in (
        ("unlink-after-apply", unlink_after_apply),
        ("stale-later-table", stale_later_table),
        ("dangling-commit-symlink", dangling_commit_symlink),
        ("symlinked-table", symlinked_table),
        ("table-reads-guarded", table_reads_guarded),
        ("committed-batch-refusal", committed_batch_refusal),
        ("directory-sync-failure", directory_sync_failure),
        ("no-nofollow-fails-closed", no_nofollow_fails_closed),
        ("malformed-inputs-and-init", malformed_inputs_and_init),
        ("external-edit-before-commit", external_edit_before_commit),
        ("malformed-journal-schema", malformed_journal_schema),
        ("oversized-journal", oversized_journal),
        ("large-tsv-field", large_tsv_field),
        ("surrogate-input", surrogate_input),
    ):
        try:
            problems = scenario(module, scratch)
        except Exception as exc:  # a crash is a failed scenario, not a mystery
            problems = [f"raised {type(exc).__name__}: {exc}"]
        if problems:
            failures += 1
            for problem in problems:
                print(f"FAIL {name}: {problem}", file=sys.stderr)
        else:
            print(f"ok {name}")
    if failures:
        print(f"{failures} journal fault scenario(s) failed", file=sys.stderr)
        return 1
    print("journal fault injection passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
