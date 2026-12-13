#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""End-to-end tests for the journal-backed supervisor inbox."""
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

FACTORY = Path(__file__).with_name("shipwright").resolve()


class Inbox(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.store = self.root / "store"
        self.env = {**os.environ, "HOME": str(self.root), "SHIPWRIGHT_STORE": str(self.store)}
        for key in ("SHIPWRIGHT_CRASH_AFTER", "SHIPWRIGHT_TEST_HOOK"):
            self.env.pop(key, None)
        self.run_cli("init")
        self.run_cli("task", "create", "example", "--id", "t1")

    def run_cli(self, *args, code=0, **env):
        result = subprocess.run([sys.executable, str(FACTORY), *args], cwd=self.root,
                                env={**self.env, **env}, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def emit(self, ident, message="look here", **kwargs):
        return self.run_cli("inbox", "emit", "t1", ident, "w1", "worker_blocked", message, **kwargs)

    def pending(self, *args):
        return json.loads(self.run_cli("inbox", "pending", *args).stdout)

    def test_retries_and_ack_are_per_event(self):
        self.assertEqual(json.loads(self.emit("a").stdout), json.loads(self.emit("a").stdout))
        self.assertIn("conflict", self.emit("a", "different", code=1).stderr)
        self.emit("b")
        first, second = self.pending()
        self.assertEqual([first["sequence"], second["sequence"]], [1, 2])
        self.assertEqual(self.pending("--limit", "1"), [first])
        self.run_cli("inbox", "ack", "a")
        table = self.store / "events.tsv"
        snapshot = table.read_bytes()
        self.run_cli("inbox", "ack", "a")
        self.emit("a")
        self.assertEqual(table.read_bytes(), snapshot)
        self.assertEqual(self.pending(), [second])
        self.run_cli("inbox", "ack", "unknown", code=1)
        self.assertEqual(self.pending(), [second])

    def test_simultaneous_producers_and_exact_retries(self):
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(self.emit, ["same"] * 5 + [f"e{i}" for i in range(8)]))
        events = self.pending()
        self.assertEqual([e["sequence"] for e in events], list(range(1, 10)))
        self.assertEqual({e["event_id"] for e in events}, {"same", *(f"e{i}" for i in range(8))})

    def test_crash_before_apply_recovers_emit_and_ack(self):
        crash = dict(code=9, SHIPWRIGHT_TEST_HOOK="1", SHIPWRIGHT_CRASH_AFTER="journal")
        self.assertEqual(self.emit("a", **crash).stdout, "")
        self.emit("a")
        self.emit("b")
        self.assertEqual([e["event_id"] for e in self.pending()], ["a", "b"])
        crash["SHIPWRIGHT_CRASH_AFTER"] = "applied:events.tsv"
        self.assertEqual(self.run_cli("inbox", "ack", "a", **crash).stdout, "")
        self.assertEqual([e["event_id"] for e in self.pending()], ["b"])

    def test_existing_reads_and_notice_bounds(self):
        message = "é" * 1024
        self.emit("a" * 128, message)
        self.assertEqual(self.pending()[0]["message"], message)
        self.emit("b", message + "z", code=1)
        self.emit("b" * 129, code=1)
        self.run_cli("inbox", "emit", "t1", "b", "w1", "review_requested", "ready",
                     "--commit-sha", "bad", code=1)
        self.run_cli("inbox", "pending", "--limit", "101", code=1)
        self.run_cli("inbox", "ack", "a" * 128)
        self.run_cli("report")
        report = json.loads(self.run_cli("report", "--json").stdout)
        self.assertEqual([item["kind"] for item in report["recent_events"]][-2:], ["inbox.emit", "inbox.ack"])
        self.assertIn("CREATED", self.run_cli("status").stdout)
        self.assertIn("CREATED", self.run_cli("task", "show", "t1").stdout)
        self.assertIn("CREATED", self.run_cli("task", "list").stdout)

    def test_sequence_corruption_refused(self):
        self.emit("a")
        table = self.store / "events.tsv"
        contents = table.read_text(encoding="utf-8")
        # csv.DictWriter doubles quotes inside the JSON detail cell.
        changed = contents.replace('""sequence"":1', '""sequence"":2')
        self.assertNotEqual(contents, changed)
        table.write_text(changed, encoding="utf-8")
        self.assertIn("nonconsecutive sequence", self.run_cli("inbox", "pending", code=1).stderr)
        self.assertEqual(table.read_text(encoding="utf-8"), changed)

    def test_validation_and_corruption(self):
        table = self.store / "events.tsv"
        snapshot = table.read_bytes()
        self.emit("a", "é" * 1200, code=1)
        self.run_cli("inbox", "emit", "missing", "a", "w", "worker_blocked", "hi", code=1)
        self.assertEqual(table.read_bytes(), snapshot)
        with table.open("a", encoding="utf-8", newline="") as handle:
            csv.writer(handle, delimiter="\t").writerow(["ts", "inbox.emit", "t1", "{}"])
        self.assertIn("corrupt inbox", self.run_cli("inbox", "pending", code=1).stderr)
        self.emit("a", code=1)


if __name__ == "__main__":
    unittest.main()
