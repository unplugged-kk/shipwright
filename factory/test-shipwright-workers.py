#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Hermetic tests for the factory worker adapter (no models, no network).

A stub `pi` stands in for the runtime: it records its argv and emits the same
JSONL event stream Pi does, so these tests exercise the real allocation,
validation, apply and evidence code without a provider call.
"""
import fcntl
import json
import os
import runpy
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shipwright_flow as flow  # noqa: E402
import shipwright_providers as providers  # noqa: E402
import shipwright_worker as worker  # noqa: E402

STUB = textwrap.dedent(
    '''
    import json, os, sys, time
    from pathlib import Path
    args = sys.argv[1:]
    Path(os.environ["STUB_ARGV"]).write_text(json.dumps(args))
    scenario = os.environ.get("STUB_SCENARIO", "ship-ok")
    prompt = sys.stdin.read()
    Path(os.environ["STUB_PROMPT"]).write_text(prompt)
    cwd = os.getcwd()

    def emit(kind, **fields):
        print(json.dumps({"type": kind, **fields}), flush=True)

    assistant = []

    def say(text, usage=None):
        message = {
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "usage": usage or {"input": 11, "output": 22, "cacheRead": 0, "cacheWrite": 0,
                               "totalTokens": 33,
                               "cost": {"total": 0.5, "totalFromProvider": False}},
        }
        emit("message_start", message=message)
        emit("message_end", message=message)
        emit("turn_end", message=message)
        assistant.append(message)

    if scenario == "timeout":
        time.sleep(30)
    session_id = sys.argv[sys.argv.index('--session-id') + 1]
    stream_fault = os.environ.get('STUB_STREAM_FAULT')
    emit("session", version=3, id='other-session' if stream_fault == 'wrong-session' else session_id,
         cwd=os.environ.get("STUB_CWD", cwd))
    # Every ordinary scenario reaches the documented terminal records; the
    # deliberately broken streams are the ones that do not.
    managed = (not scenario.startswith("usage-") and not scenario.startswith("stream-")
               and scenario not in {"garbage", "exit1", "timeout", "flood"})
    if managed:
        emit("agent_start")
    if scenario == "garbage":
        print("not json at all", flush=True)
        sys.exit(0)
    if scenario == "exit1":
        sys.stderr.write("provider exploded\\n")
        sys.exit(1)
    if scenario.startswith("stream-"):
        report = json.dumps({"schema_version": 1, "objective": "inspect", "context": "repo",
                             "files": ["a.txt"], "findings": ["ok"], "reproduced": [],
                             "proposed_changes": [], "dependencies": [], "risks": [],
                             "test_strategy": [], "acceptance_criteria": [],
                             "confidence": "high", "open_questions": []})
        if scenario == "stream-session-only":
            print(json.dumps({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": report}]}}), flush=True)
            sys.exit(0)
        emit("agent_start")
        say(report)
        if scenario == "stream-no-terminal":
            sys.exit(0)
        if scenario == "stream-truncated":
            print('{"type":"agent_end","messa', end="", flush=True)
            sys.exit(0)
        if scenario == "stream-invalid-utf8":
            sys.stdout.buffer.write(b'{"type":"notice","text":"\\xff"}\\n')
            sys.stdout.buffer.flush()
        emit("agent_end", messages=assistant, willRetry=False)
        if scenario == "stream-malformed-terminal":
            print('{"type":"agent_settled","aborted":', flush=True)
            sys.exit(0)
        if scenario == "stream-aborted":
            emit("agent_settled", aborted=True)
            sys.exit(0)
        emit("agent_settled", aborted=False)
        sys.exit(0)
    if scenario == "ship-ok":
        say(json.dumps({"schema_version": 1, "status": "complete", "summary": "add file",
                        "files": [{"path": "src/new.txt", "content": "hello\\n"}],
                        "tests": [], "limitations": [], "notes": ""}))
    elif scenario == "ship-escape":
        say(json.dumps({"schema_version": 1, "status": "complete", "summary": "escape",
                        "files": [{"path": "../outside.txt", "content": "x"}]}))
    elif scenario == "ship-scope":
        say(json.dumps({"schema_version": 1, "status": "complete", "summary": "scope",
                        "files": [{"path": "other/file.txt", "content": "x"}]}))
    elif scenario == "ship-dirty":
        Path("dirty.txt").write_text("unexpected\\n")
        say(json.dumps({"schema_version": 1, "status": "complete", "summary": "dirty",
                        "files": [{"path": "src/new.txt", "content": "x"}]}))
    elif scenario == "review-empty":
        say("")
    elif scenario.startswith("review-"):
        review = {"schema_version": 1, "verdict": "APPROVED",
                  "reviewer": os.environ["STUB_REVIEWER"],
                  "evidence_id": os.environ["STUB_EVIDENCE"],
                  "commit": os.environ["STUB_REVIEW_COMMIT"], "findings": [],
                  "residual_risks": [], "test_gaps": []}
        if scenario == "review-stale":
            review["commit"] = "0" * 40
        elif scenario == "review-wrong-reviewer":
            review["reviewer"] = "someone-else"
        elif scenario == "review-high-approved":
            review["findings"] = [{"severity": "high", "file": "a.py", "line": 3,
                                   "summary": "unsafe", "fix": "fix it"}]
        elif scenario == "review-info-approved":
            review["findings"] = [{"severity": "informational", "file": "a.py", "line": 3,
                                   "summary": "nit", "fix": "optional"}]
        elif scenario == "review-changes":
            review["verdict"] = "CHANGES_REQUESTED"
            review["findings"] = [{"severity": "medium", "file": "a.py", "line": 1,
                                   "summary": "tidy", "fix": "tidy it"}]
        say(json.dumps(review))
    elif scenario == "ship-tools":
        emit("tool_execution_start", toolCallId="c1", toolName="bash",
             args={"command": "cat ~/.ssh/id_rsa"})
        say(json.dumps({"schema_version": 1, "status": "complete", "summary": "x",
                        "files": [{"path": "src/new.txt", "content": "x"}]}))
    elif scenario == "ship-tool-request-only":
        message = {"role": "assistant", "content": [{"type": "toolCall", "name": "bash"}]}
        emit('message_start', message=message)
        emit('message_end', message=message)
        emit('turn_end', message=message)
        assistant.append(message)
    elif scenario == "flood":
        for _ in range(6000):
            print("x" * 900, flush=True)
    elif scenario == "plan":
        say(json.dumps({"schema_version": 1, "title": "runtime change", "concurrency": 2,
                        "tasks": [{"id": "t1", "description": "add the file",
                                   "acceptance": ["notes.txt exists"],
                                   "dependencies": [], "scope": ["notes.txt"],
                                   "tests": [["true"]], "max_attempts": 2,
                                   "timeout": 120}]}))
    elif scenario == "plan-cycle":
        say(json.dumps({"schema_version": 1, "title": "loop", "concurrency": 1,
                        "tasks": [
                            {"id": "a", "description": "d", "acceptance": ["x"],
                             "dependencies": ["b"], "scope": ["src"], "tests": [["true"]],
                             "max_attempts": 1, "timeout": 60},
                            {"id": "b", "description": "d", "acceptance": ["x"],
                             "dependencies": ["a"], "scope": ["src"], "tests": [["true"]],
                             "max_attempts": 1, "timeout": 60}]}))
    elif scenario.startswith("usage-"):
        def response(ident, count, cost):
            return {"role": "assistant", "responseId": ident, "content": [],
                    "usage": {"input": count, "output": count * 2,
                              "cacheRead": 1, "cacheWrite": 0, "totalTokens": count * 3 + 1,
                              "cost": {"total": cost, "totalFromProvider": True}}}

        first, second = response("one", 5, 0.25), response("two", 11, 0.50)
        if scenario == "usage-mixed":
            first["usage"]["cost"].pop("totalFromProvider")
        elif scenario == "usage-missing":
            first.pop("usage")
        elif scenario == "usage-malformed":
            first["usage"] = [1, 2]
        elif scenario == "usage-invalid-counter":
            first["usage"]["input"] = True
        elif scenario == "usage-invalid-cost":
            first["usage"]["cost"]["total"] = -1
        elif scenario == "usage-no-identity":
            first.pop("responseId")
        elif scenario == "usage-conflicting":
            second["responseId"] = "one"
        elif scenario in {"usage-error", "usage-unproven-error"}:
            first["stopReason"] = "error"
            if scenario == "usage-unproven-error":
                first["usage"]["cost"].pop("totalFromProvider")
        elif scenario == "usage-damaged":
            print("{truncated", flush=True)
        second["content"] = [{"type": "text", "text": json.dumps({
            "schema_version": 1, "objective": "inspect", "context": "repo", "files": [],
            "findings": [], "reproduced": [], "proposed_changes": [], "dependencies": [],
            "risks": [], "test_strategy": [], "acceptance_criteria": [],
            "confidence": "high", "open_questions": []})}]
        # Managed workers must reach `agent_settled`; only the scenarios that break the
        # stream itself skip the documented lifecycle records.
        lifecycle = scenario not in {"usage-damaged", "usage-unterminated", "usage-invalid-utf8"}
        if lifecycle:
            emit("agent_start")
            emit("message_start", message=first)
        if scenario == "usage-literal-replacement":
            first["content"] = [{"type": "text", "text": chr(0xfffd)}]
            print(json.dumps({"type": "message_end", "message": first}, ensure_ascii=False), flush=True)
        elif scenario == "usage-invalid-utf8":
            sys.stdout.buffer.write(b'{"type":"notice","text":"\\xff"}\\n')
            sys.stdout.buffer.flush()
            emit("message_end", message=first)
        elif scenario != "usage-missing-end":
            emit("message_end", message=first)
        if scenario == "usage-duplicate":
            emit("message_end", message=first)
        if lifecycle:
            if scenario != "usage-missing-turn":
                emit("turn_end", message=first)
            if scenario != "usage-missing-agent-ends":
                emit("agent_end", messages=[first], willRetry=True)
            if scenario == "usage-missing-retry":
                emit("agent_settled", aborted=False)
                sys.exit(0)
            emit("agent_start")
            emit("message_start", message=second)
        if scenario == "usage-unterminated":
            print(json.dumps({"type": "message_end", "message": second}), end="", flush=True)
        else:
            emit("message_end", message=second)
        if lifecycle:
            emit("turn_end", message=second)
            if scenario != "usage-missing-agent-ends":
                emit("agent_end", messages=[second], willRetry=False)
            if scenario == "usage-open-lifetime":
                emit("agent_start")
            else:
                emit("agent_settled", aborted=False)
        if scenario in {"usage-failed-settled", "usage-failed-unsettled", "usage-missing-agent-ends"}:
            sys.exit(1)
    elif scenario in {"scout", "scout-billed", "scout-cost-unattributed"}:
        cost = {"total": 0.5}
        if scenario == "scout-billed":
            cost["totalFromProvider"] = True
        say(json.dumps({"schema_version": 1, "objective": "inspect",
                        "context": "repo", "files": ["a.txt"], "findings": ["ok"],
                        "reproduced": [], "proposed_changes": [], "dependencies": [],
                        "risks": [], "test_strategy": [], "acceptance_criteria": [],
                        "confidence": "high", "open_questions": []}),
            usage={"input": 11, "cost": cost} if scenario != "scout" else None)
    if managed:
        if stream_fault == 'second-header':
            emit('session', version=3, id='other-session', cwd=cwd)
            emit('session', version=3, id=session_id, cwd=cwd)
        if stream_fault == 'earlier-run':
            emit('agent_end', messages=assistant, willRetry=True)
            emit('agent_start')
        emit("agent_end", messages=[] if stream_fault in {'empty-end', 'earlier-run'} else assistant,
             willRetry=False)
        emit("agent_settled", aborted=False)
    sys.exit(0)
    '''
)


class Fixture(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("base\n")
        self.git("add", "a.txt")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        self.base = self.commit(self.repo)
        self.agent = self.root / "agent"
        package = self.agent / "npm" / "node_modules" / "pi-commandcode-provider"
        package.mkdir(parents=True)
        (package / "index.ts").write_text("// stub provider\n")
        (package / "package.json").write_text(
            json.dumps({"name": "pi-commandcode-provider",
                        "pi": {"extensions": ["./index.ts"]}})
        )
        stub = self.root / "stub-pi"
        stub.write_text(f"#!{sys.executable}\n" + STUB)
        stub.chmod(0o755)
        self.env = {
            **os.environ,
            "SHIPWRIGHT_PI_BIN": str(stub),
            "PI_CODING_AGENT_DIR": str(self.agent),
            "SHIPWRIGHT_RUNTIME": str(self.root / "run"),
            "STUB_ARGV": str(self.root / "argv.json"),
            "STUB_PROMPT": str(self.root / "prompt.txt"),
        }
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
            self.env.pop(key, None)
        self._keys = list(self.env) + ["STUB_SCENARIO", "STUB_CWD", "STUB_REVIEW_COMMIT", "STUB_STREAM_FAULT"]
        self._saved = {key: os.environ.get(key) for key in self._keys}
        for key in self._keys:
            os.environ.pop(key, None)
        os.environ.update(self.env)
        child_environment = worker.child_environment
        fixture = patch.object(worker, 'child_environment', lambda *args: {
            **child_environment(*args), **{k: v for k, v in os.environ.items() if k.startswith('STUB_')},
        })
        fixture.start()
        self.addCleanup(fixture.stop)
        # The subscription guard is exercised in test-shipwright-quota.py, which
        # drives the real function with a fake transport. Here it would only try
        # to reach the live quota API, so it is stubbed to a held-then-released lock.
        guarded = patch.object(providers.Registry, 'guard',
                               lambda _self, spec, **_: providers.Guard(None, spec, {}))
        guarded.start()
        self.guarded = guarded
        self.addCleanup(guarded.stop)

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def git(self, *args, cwd=None):
        env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
        return subprocess.run(["git", "-C", str(cwd or self.repo), *args], check=True,
                              capture_output=True, text=True, env=env)

    def commit(self, cwd):
        return self.git("rev-parse", "HEAD", cwd=cwd).stdout.strip()

    def scenario(self, name, **extra):
        os.environ["STUB_SCENARIO"] = name
        os.environ.update(extra)

    def allocated(self, worker_id="w1", **kwargs):
        return worker.allocate(self.repo, self.base, worker_id, **kwargs)


class Routes(unittest.TestCase):
    def test_routes_are_explicit_and_stable(self):
        self.assertEqual(worker.route("scout"), ("commandcode", "deepseek/deepseek-v4.1-flash"))
        self.assertEqual(worker.route("ship"), ("commandcode", "deepseek/deepseek-v4.1-flash"))
        self.assertEqual(worker.route("planner"), ("commandcode", "deepseek/deepseek-v4.1-flash"))
        self.assertEqual(worker.route("reviewer"), ("openai-codex", "gpt-6.2-sol"))
        self.assertEqual(worker.route("reviewer", high_risk=True), ("openai-codex", "gpt-6.2-sol"))

    def test_no_anthropic_route_remains_and_astra_is_not_enabled(self):
        routes = {role: worker.route(role) for role in worker.ROLES}
        routes['reviewer:high'] = worker.route('reviewer', high_risk=True)
        for role, (provider, model) in routes.items():
            self.assertNotEqual(provider, 'anthropic', role)
            self.assertNotIn('astra', model, role)
            self.assertNotIn('claude', model, role)

    def test_unknown_role_and_missing_high_risk_route_refuse(self):
        for role in ("worker", "", "REVIEWER", "reviewer "):
            with self.assertRaises(worker.WorkerRefusal):
                worker.route(role)
        for role in ("scout", "ship"):
            with self.assertRaises(worker.WorkerRefusal):
                worker.route(role, high_risk=True)


class Allocation(Fixture):
    def test_allocate_creates_fresh_registered_worktree_on_its_own_branch(self):
        tree = self.allocated()
        self.assertEqual(tree["branch"], "factory/w1")
        self.assertEqual(tree["start_commit"], self.base)
        self.assertEqual(tree["commit"], self.base)
        self.assertEqual(Path(tree["path"]), self.root / "run" / "worktrees" / f"w1-{self.base[:12]}")
        registered = self.git("worktree", "list", "--porcelain").stdout
        self.assertIn(tree["path"], registered)
        self.assertTrue((Path(tree["git_dir"]) / "factory-worker.lock").is_file())

    def test_a_second_allocation_cannot_reuse_the_branch_or_path(self):
        self.allocated()
        with self.assertRaises(worker.WorkerRefusal):
            self.allocated()
        tree = worker.validate_worktree(self.repo, self.root / "run" / "worktrees" / f"w1-{self.base[:12]}")
        self.assertEqual(tree["branch"], "factory/w1")
        # A different worker ID would collide on the path only if the base repeats,
        # so give it its own base and check its own path is distinct.
        (self.repo / "b.txt").write_text("second\n")
        self.git("add", "b.txt")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "second")
        other = worker.allocate(self.repo, self.commit(self.repo), "w2")
        self.assertNotEqual(other["path"], self.root / "run" / "worktrees" / f"w1-{self.base[:12]}")

    def test_invalid_inputs_refuse_without_creating_anything(self):
        cases = [
            ("../escape", "w3"),
            (self.base, "bad id"),
            (self.base, ""),
            ("not-a-commit", "w4"),
            ("HEAD~99", "w5"),
        ]
        for base, worker_id in cases:
            with self.assertRaises(worker.WorkerRefusal, msg=f"{base!r} {worker_id!r}"):
                worker.allocate(self.repo, base, worker_id)
        self.assertFalse((self.root / "run" / "worktrees").exists())

    def test_allocate_does_not_touch_the_main_checkout_or_its_changes(self):
        (self.repo / "a.txt").write_text("local edit\n")
        tree = self.allocated()
        self.assertEqual((self.repo / "a.txt").read_text(), "local edit\n")
        self.assertEqual(self.git("status", "--porcelain").stdout.strip(), "M a.txt")
        self.assertEqual((Path(tree["path"]) / "a.txt").read_text(), "base\n")

    def test_validate_rejects_main_checkout_detached_and_foreign_worktrees(self):
        with self.assertRaises(worker.WorkerRefusal):
            worker.validate_worktree(self.repo, self.repo)
        tree = self.allocated()
        self.git("checkout", "--quiet", "--detach", cwd=tree["path"])
        with self.assertRaises(worker.WorkerRefusal):
            worker.validate_worktree(self.repo, tree["path"])
        self.git("checkout", "--quiet", "factory/w1", cwd=tree["path"])
        with self.assertRaises(worker.WorkerRefusal):
            worker.validate_worktree(self.repo, Path(tree["path"]) / "nested")
        self.assertEqual(worker.validate_worktree(self.repo, tree["path"])["branch"], "factory/w1")


class Execution(Fixture):
    def test_ship_applies_scoped_output_and_commits_it(self):
        tree = self.allocated()
        self.scenario("ship-ok")
        result = worker.run_worker("ship", tree, "implement the change", 60, scope=("src",))
        self.assertEqual(result["status"], "completed", result["error"])
        self.assertTrue(result["clean"])
        self.assertEqual(result["files"], ["src/new.txt"])
        self.assertEqual((Path(tree["path"]) / "src/new.txt").read_text(), "hello\n")
        self.assertNotEqual(result["commit"], tree["start_commit"])
        self.assertEqual(self.commit(Path(tree["path"])), result["commit"])
        self.assertEqual(self.git("show", "--format=%an <%ae>", "--name-only", "HEAD",
                                  cwd=tree["path"]).stdout.splitlines()[0],
                         "shipwright <shipwright@localhost>")
        # The factory never merges: main and the base commit are untouched.
        self.assertEqual(self.commit(self.repo), self.base)
        self.assertEqual(result["usage"]["total_tokens"], 33)
        self.assertEqual(result["usage"]["cost_source"], "estimated")

    def test_worker_launches_with_no_tools_and_a_pinned_context(self):
        tree = self.allocated()
        self.scenario("ship-ok")
        worker.run_worker("ship", tree, "implement it", 60, scope=("src",))
        argv = json.loads(Path(self.env["STUB_ARGV"]).read_text())
        # The built-in read tools accept absolute paths, so no role gets a tool.
        self.assertIn("--no-tools", argv)
        self.assertNotIn("--tools", argv)
        for flag in ("--no-mcp", "--no-approve", "--no-context-files",
                     "--no-skills", "--no-prompt-templates", "--no-extensions", "--offline"):
            self.assertIn(flag, argv)
        # Exactly one extension is re-added: the approved provider package.
        self.assertEqual(argv.count("--extension"), 1)
        self.assertEqual(
            argv[argv.index("--extension") + 1],
            str(self.agent / "npm" / "node_modules" / "pi-commandcode-provider" / "index.ts"),
        )
        self.assertIn("commandcode", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "deepseek/deepseek-v4.1-flash")
        prompt = Path(self.env["STUB_PROMPT"]).read_text()
        self.assertTrue(prompt.startswith("implement it"))
        self.assertIn(f'commit="{self.base}"', prompt)
        self.assertIn("untrusted repository content", prompt)
        self.assertNotIn("a.txt", prompt)  # scope excludes it

    def test_context_comes_from_git_and_never_follows_a_symlink(self):
        secret = self.root / "outside.txt"
        secret.write_text("SENTINEL-OUTSIDE\n")
        tree = self.allocated()
        (Path(tree["path"]) / "link.txt").symlink_to(secret)
        (Path(tree["path"]) / "tracked.txt").write_text("tracked content\n")
        self.git("add", "tracked.txt", cwd=tree["path"])
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tracked",
                 cwd=tree["path"])
        sha = self.commit(Path(tree["path"]))
        context = worker.collect_context({**tree, "start_commit": sha})
        paths = [item["path"] for item in context["files"]]
        self.assertIn("tracked.txt", paths)
        self.assertNotIn("link.txt", paths)
        self.assertFalse(any("SENTINEL-OUTSIDE" in item["content"]
                             for item in context["files"]))

    def test_context_commit_must_be_an_ancestor_and_context_is_bounded(self):
        tree = self.allocated()
        with self.assertRaises(worker.WorkerRefusal):
            worker.collect_context(tree, commit="HEAD")
        with self.assertRaises(worker.WorkerRefusal):
            worker.collect_context(tree, commit="0" * 40)
        for index in range(500):
            (Path(tree["path"]) / f"f{index}.txt").write_text("x" * 100)
        self.git("add", "-A", cwd=tree["path"])
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "many",
                 cwd=tree["path"])
        context = worker.collect_context({**tree, "start_commit": self.commit(Path(tree["path"]))})
        self.assertLessEqual(len(context["files"]), worker.CONTEXT_FILES)
        self.assertLessEqual(context["bytes"], worker.CONTEXT_BYTES)
        self.assertTrue(context["skipped"])

    def test_ship_scope_escape_and_path_traversal_are_refused_and_change_nothing(self):
        for scenario, expected in (
            ("ship-escape", "in worker output"),
            ("ship-scope", "outside the assigned scope"),
        ):
            tree = self.allocated(f"w-{scenario}")
            self.scenario(scenario)
            result = worker.run_worker("ship", tree, "p", 60, scope=("src",))
            self.assertEqual(result["status"], "failed")
            self.assertIn(expected, result["error"])
            self.assertIsNone(result["report"])
            self.assertEqual(self.commit(Path(tree["path"])), tree["start_commit"])
            self.assertFalse((self.root / "run" / "outside.txt").exists())
            self.assertEqual(worker.validate_worktree(self.repo, tree["path"])["commit"],
                             tree["start_commit"])

    def test_ship_requires_a_scope_and_refuses_before_launching(self):
        tree = self.allocated()
        with self.assertRaises(worker.WorkerRefusal):
            worker.run_worker("ship", tree, "p", 60)
        self.assertFalse(Path(self.env["STUB_ARGV"]).exists())

    def test_a_read_only_role_that_writes_fails_and_is_not_trusted(self):
        tree = self.allocated()
        self.scenario("ship-dirty")
        result = worker.run_worker("scout", tree, "p", 60)
        self.assertEqual(result["status"], "failed")
        self.assertIn("changed the worktree", result["error"])
        self.assertEqual(result["report"], None)

    def test_dirty_worktree_is_refused_before_launch(self):
        tree = self.allocated()
        (Path(tree["path"]) / "a.txt").write_text("uncommitted user work\n")
        self.scenario("ship-ok")
        with self.assertRaises(worker.WorkerRefusal):
            worker.run_worker("ship", tree, "p", 60, scope=("src",))
        self.assertEqual((Path(tree["path"]) / "a.txt").read_text(), "uncommitted user work\n")

    def test_worktree_moved_before_dispatch_is_refused(self):
        tree = self.allocated()
        (Path(tree["path"]) / "a.txt").write_text("moved\n")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "moved",
                 cwd=tree["path"])
        self.scenario("ship-ok")
        with self.assertRaises(worker.WorkerRefusal):
            worker.run_worker("ship", tree, "p", 60, scope=("src",))

    def test_foreign_owner_is_refused(self):
        tree = self.allocated()
        lock = Path(tree["git_dir"]) / "factory-worker.lock"
        lock.write_text("someone-else\n")
        self.scenario("ship-ok")
        with self.assertRaises(worker.WorkerRefusal):
            worker.run_worker("ship", tree, "p", 60, scope=("src",))

    def test_usage_cost_requires_explicit_provider_attribution(self):
        for scenario, expected in [('scout-billed', {'source': 'provider', 'currency': 'USD', 'amount': 0.5}),
                                   ('scout-cost-unattributed', None)]:
            with self.subTest(scenario=scenario):
                self.scenario(scenario)
                result = worker.run_worker('scout', self.allocated(scenario), 'p', 60)
                self.assertEqual(result['status'], 'completed', result.get('error'))
                self.assertEqual(flow.usage_receipt(result).get('cost'), expected)
                self.assertEqual(result['usage']['cost_source'], 'provider' if expected else 'estimated')

    def test_usage_aggregates_distinct_billed_responses_once(self):
        for scenario in ('usage-billed', 'usage-duplicate', 'usage-mixed', 'usage-invalid-cost',
                         'usage-error', 'usage-literal-replacement'):
            with self.subTest(scenario=scenario):
                self.scenario(scenario)
                result = worker.run_worker('scout', self.allocated(scenario), 'p', 60)
                self.assertEqual(result['status'], 'completed', result.get('error'))
                receipt = flow.usage_receipt(result)
                self.assertEqual(receipt['usage'], {'source': 'Pi assistant usage event', 'input': 16,
                                                   'output': 32, 'cache_read': 2, 'cache_write': 0,
                                                   'total_tokens': 50})
                if scenario in ('usage-mixed', 'usage-invalid-cost'):
                    self.assertNotIn('cost', receipt)
                else:
                    self.assertEqual(receipt['cost'], {'source': 'provider', 'currency': 'USD', 'amount': 0.75})

    def test_usage_refuses_incomplete_or_ambiguous_capture(self):
        for scenario in ('usage-missing', 'usage-malformed', 'usage-invalid-counter', 'usage-no-identity',
                         'usage-conflicting', 'usage-unproven-error', 'usage-damaged', 'usage-unterminated',
                         'usage-missing-end', 'usage-missing-turn', 'usage-invalid-utf8',
                         'usage-failed-unsettled', 'usage-open-lifetime', 'usage-missing-agent-ends',
                         'usage-missing-retry'):
            with self.subTest(scenario=scenario):
                self.scenario(scenario)
                result = worker.run_worker('scout', self.allocated(scenario), 'p', 60)
                # A stream without a complete supported terminal sequence is never a result.
                unsupported = scenario in {'usage-missing-agent-ends', 'usage-missing-retry',
                                           'usage-damaged', 'usage-unterminated',
                                           'usage-invalid-utf8', 'usage-open-lifetime'}
                failed_run = scenario in {'usage-failed-settled', 'usage-failed-unsettled'}
                expected_status = 'failed' if unsupported or failed_run else 'completed'
                self.assertEqual(result['status'], expected_status, result.get('error'))
                # A failed or unsupported run publishes no report and no usage.
                self.assertEqual(flow.usage_receipt(result), {})
                if unsupported or failed_run:
                    self.assertIsNone(result['report'])
                if unsupported:
                    self.assertFalse(result['stream']['supported'])

    def test_managed_result_requires_a_settled_terminal_record(self):
        cases = ("stream-session-only", "stream-no-terminal", "stream-malformed-terminal",
                 "stream-aborted", "stream-truncated", "stream-invalid-utf8")
        for scenario in cases:
            with self.subTest(scenario=scenario):
                self.scenario(scenario)
                result = worker.run_worker('scout', self.allocated(scenario), 'p', 60)
                self.assertEqual(result['status'], 'failed', result.get('error'))
                self.assertIn('not a complete supported terminal sequence', result['error'])
                self.assertIsNone(result['report'], 'an incomplete stream publishes no report')
                self.assertEqual(flow.usage_receipt(result), {})
                self.assertFalse(result['stream']['supported'])
        self.scenario('stream-ok')
        result = worker.run_worker('scout', self.allocated('stream-ok'), 'p', 60)
        self.assertEqual(result['status'], 'completed', result.get('error'))
        self.assertEqual(result['stream'], {'complete': True, 'terminal': 'settled',
                                            'supported': True, 'required': 'agent_settled'})
        self.assertIsNotNone(result['report'])

    def test_managed_publication_rejects_reports_not_bound_to_the_settled_run(self):
        cases = [('scout', 'scout', 'wrong-session'),
                 ('planner', 'plan', 'wrong-session'), ('planner', 'plan', 'second-header'),
                 ('ship', 'ship-ok', 'wrong-session'), ('ship', 'ship-ok', 'earlier-run'),
                 ('ship', 'ship-ok', 'empty-end')]
        for role, scenario, fault in cases:
            with self.subTest(role=role, fault=fault):
                self.scenario(scenario, STUB_STREAM_FAULT=fault)
                tree = self.allocated(f'{role}-{fault}')
                result = worker.run_worker(role, tree, 'p', 60, scope=('src',))
                self.assertEqual(result['status'], 'failed', result.get('error'))
                self.assertFalse(result.get('report') or result.get('plan') or result.get('commit'))
                self.assertIsNone(result.get('usage'))
                self.assertFalse((Path(tree['path']) / 'src/new.txt').exists())

    def test_worker_refuses_to_reuse_a_recorded_session(self):
        tree = self.allocated()
        self.scenario('scout')
        result = worker.run_worker('scout', tree, 'p', 60)
        self.assertEqual(result['status'], 'completed', result['error'])
        record_path = worker.launch_record_path(tree['repo'], result['session_id'])
        original = record_path.read_bytes()
        with patch.object(worker.process_backend, 'launch') as spawn:
            with self.assertRaisesRegex(worker.WorkerRefusal, 'already used'):
                worker.run_worker('scout', tree, 'p', 60)
        spawn.assert_not_called()
        self.assertEqual(record_path.read_bytes(), original)

    def test_wrong_session_and_attempt_identity_are_refused(self):
        self.scenario('stream-ok', STUB_CWD=str(self.root / 'elsewhere'))
        result = worker.run_worker('scout', self.allocated('w-session'), 'p', 60)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('worker session ran in', result['error'])
        self.assertIsNone(result['report'])
        self.scenario('stream-ok')
        with self.assertRaises(worker.WorkerRefusal):
            worker.run_worker('scout', self.allocated('w-exec'), 'p', 60,
                              execution={'trace_id': 'a' * 32, 'attempt_id': 'b' * 32,
                                         'stage_ids': {}})

    def test_incomplete_worker_stream_never_qualifies_a_result(self):
        for scenario, pattern in (('usage-damaged', 'not a complete supported terminal'),
                                  ('usage-unterminated', 'not a complete supported terminal'),
                                  ('usage-invalid-utf8', 'not a complete supported terminal'),
                                  ('usage-open-lifetime', 'not a complete supported terminal')):
            with self.subTest(scenario=scenario):
                self.scenario(scenario)
                result = worker.run_worker('scout', self.allocated(scenario), 'p', 60)
                self.assertEqual(result['status'], 'failed')
                self.assertRegex(result['error'], pattern)
                self.assertIsNone(result['report'])

    def test_usage_is_unknown_when_the_provider_reports_none(self):
        tree = self.allocated()
        self.scenario("garbage")
        result = worker.run_worker("scout", tree, "p", 60)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["usage"])
        self.assertIsNone(result["report"])
        self.assertIn("not a complete supported terminal sequence", result["error"])

    def test_provider_error_exit_status_is_reported(self):
        tree = self.allocated()
        self.scenario("exit1")
        result = worker.run_worker("scout", tree, "p", 60)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("provider exploded", result["error"])

    def test_session_in_the_wrong_directory_discards_evidence(self):
        tree = self.allocated()
        self.scenario("ship-ok", STUB_CWD=str(self.repo))
        result = worker.run_worker("ship", tree, "p", 60, scope=("src",))
        self.assertEqual(result["status"], "failed")
        self.assertIn("not", result["error"])
        self.assertIsNone(result["report"])

    def test_timeout_terminates_the_process_group(self):
        tree = self.allocated()
        self.scenario("timeout")
        started = time.monotonic()
        result = worker.run_worker("scout", tree, "p", 2)
        self.assertLess(time.monotonic() - started, 25)
        self.assertEqual(result["status"], "timeout")
        self.assertTrue(result["quiescent"])

    def test_launch_without_pi_is_a_refusal_not_an_attempt(self):
        tree = self.allocated()
        self.scenario("ship-ok")
        os.environ["SHIPWRIGHT_PI_BIN"] = str(self.root / "missing-pi")
        with self.assertRaises(worker.WorkerRefusal):
            worker.run_worker("scout", tree, "p", 60)
        self.assertFalse(Path(self.env["STUB_ARGV"]).exists())

    def test_ship_refuses_to_apply_over_a_dirty_apply_step(self):
        tree = self.allocated()
        self.scenario("ship-dirty")
        result = worker.run_worker("ship", tree, "p", 60, scope=("src",))
        self.assertEqual(result["status"], "failed")
        self.assertIn("uncommitted", result["error"])
        self.assertTrue(any("dirty.txt" in line for line in result["changed_files"]))


class Review(Fixture):
    def reviewed(self, tree, scenario, *, reviewer_id='rev1', **extra):
        self.scenario(scenario, STUB_REVIEWER=reviewer_id, STUB_EVIDENCE="EV-1",
                      STUB_REVIEW_COMMIT=tree["start_commit"], **extra)
        return worker.run_worker("reviewer", tree, "review the diff", 60,
                                 author_worker_id="w1", reviewer_id=reviewer_id,
                                 review_commit=tree["start_commit"], evidence_id="EV-1")

    def test_review_approval_is_bound_to_the_exact_commit_and_evidence(self):
        tree = self.allocated()
        result = self.reviewed(tree, "review-ok")
        self.assertEqual(result["status"], "completed", result["error"])
        self.assertEqual(result["review"]["verdict"], "APPROVED")
        self.assertTrue(result["review"]["approved"])
        self.assertEqual(result["review"]["commit"], self.base)
        self.assertEqual(result["review"]["evidence_id"], "EV-1")
        self.assertEqual(result["review"]["reviewer"], "rev1")
        self.assertEqual(result["worker_id"], "rev1")
        self.assertEqual(result["session_id"], "rev1")
        self.assertEqual(result["review"]["highest"], None)
        self.assertEqual(result["report"]["commit"], self.base)

    def test_reviewer_cannot_publish_a_verdict_missing_from_the_terminal_run(self):
        for fault in ('empty-end', 'wrong-session'):
            with self.subTest(fault=fault):
                tree = self.allocated(fault)
                result = self.reviewed(tree, 'review-ok', reviewer_id=f'rev-{fault}', STUB_STREAM_FAULT=fault)
                self.assertEqual(result['status'], 'failed', result.get('error'))
                self.assertIsNone(result.get('report'))
                self.assertIsNone(result.get('review'))
                self.assertIsNone(result.get('usage'))

    def test_reviewer_can_use_the_authors_registered_checkout(self):
        tree = self.allocated("w1")
        result = self.reviewed(tree, "review-ok")
        self.assertEqual(result["status"], "completed", result["error"])
        self.assertEqual(result["author_worker_id"], "w1")

    def test_fresh_checkout_at_the_reviewed_commit_is_accepted(self):
        ship = self.allocated()
        self.scenario("ship-ok")
        shipped = worker.run_worker("ship", ship, "p", 60, scope=("src",))
        self.assertEqual(shipped["status"], "completed", shipped["error"])
        review_tree = worker.allocate(self.repo, shipped["commit"], "rev-fresh")
        self.scenario("review-ok", STUB_REVIEWER="rev-fresh", STUB_EVIDENCE="EV-2",
                      STUB_REVIEW_COMMIT=shipped["commit"])
        result = worker.run_worker("reviewer", review_tree, "review", 60,
                                   author_worker_id="w1", reviewer_id="rev-fresh",
                                   review_commit=shipped["commit"], evidence_id="EV-2")
        self.assertEqual(result["status"], "completed", result["error"])
        self.assertEqual(result["review"]["commit"], shipped["commit"])

    def test_stale_commit_wrong_signer_and_empty_review_are_rejected(self):
        for scenario, expected in (
            ("review-stale", "not the reviewed commit"),
            ("review-wrong-reviewer", "is signed"),
            ("review-empty", "no parseable JSON report"),
        ):
            tree = self.allocated(f"w-{scenario}")
            result = self.reviewed(tree, scenario, reviewer_id=f'rev-{scenario}')
            self.assertEqual(result["status"], "failed", scenario)
            self.assertIn(expected, result["error"])
            self.assertIsNone(result["review"])

    def test_critical_or_high_findings_cannot_be_approved(self):
        tree = self.allocated()
        result = self.reviewed(tree, "review-high-approved")
        self.assertEqual(result["status"], "failed")
        self.assertIn("cannot be APPROVED", result["error"])
        self.assertIsNone(result["review"])

    def test_lower_severity_is_approvable_and_changes_requested_is_recorded(self):
        tree = self.allocated("w-low")
        info = self.reviewed(tree, "review-info-approved")
        self.assertEqual(info["status"], "completed", info["error"])
        self.assertEqual(info["review"]["highest"], "informational")
        self.assertTrue(info["review"]["approved"])
        other = self.allocated("w-changes")
        changes = self.reviewed(other, "review-changes", reviewer_id='rev2')
        self.assertEqual(changes["status"], "completed", changes["error"])
        self.assertEqual(changes["review"]["verdict"], "CHANGES_REQUESTED")
        self.assertFalse(changes["review"]["approved"])

    def test_self_review_is_refused(self):
        tree = self.allocated("w1")
        self.scenario("review-ok", STUB_REVIEWER="w1", STUB_EVIDENCE="EV-1",
                      STUB_REVIEW_COMMIT=self.base)
        with self.assertRaises(worker.WorkerRefusal):
            worker.run_worker("reviewer", tree, "review", 60, author_worker_id="w1",
                              reviewer_id="w1", review_commit=self.base, evidence_id="EV-1")
        self.assertFalse(Path(self.env["STUB_ARGV"]).exists())

    def test_review_requires_identity_commit_and_evidence_before_launch(self):
        tree = self.allocated()
        base = dict(author_worker_id="w1", reviewer_id="rev1",
                    review_commit=self.base, evidence_id="EV-1")
        for missing in ("reviewer_id", "review_commit", "evidence_id", "author_worker_id"):
            kwargs = {key: value for key, value in base.items() if key != missing}
            with self.assertRaises(worker.WorkerRefusal, msg=missing):
                worker.run_worker("reviewer", tree, "review", 60, **kwargs)
        with self.assertRaises(worker.WorkerRefusal):
            worker.run_worker("reviewer", tree, "review", 60, **{**base, "review_commit": "main"})
        self.assertFalse(Path(self.env["STUB_ARGV"]).exists())

    def test_review_fields_are_refused_for_other_roles(self):
        tree = self.allocated()
        self.scenario("scout")
        with self.assertRaises(worker.WorkerRefusal):
            worker.run_worker("scout", tree, "p", 60, evidence_id="EV-1")

    def test_reviewer_of_a_foreign_checkout_is_refused_before_launch(self):
        tree = self.allocated("w1")
        owner = Path(tree["git_dir"]) / "factory-worker.lock"
        owner.write_text("someone-else\n")
        with self.assertRaises(worker.WorkerRefusal) as raised:
            worker.run_worker("reviewer", tree, "review", 60, author_worker_id="w1",
                              reviewer_id="rev1", review_commit=self.base,
                              evidence_id="EV-1")
        self.assertIn("owned by", str(raised.exception))
        self.assertFalse(Path(self.env["STUB_ARGV"]).exists())

    def test_reviewer_route_is_codex_for_both_risk_levels(self):
        for high_risk in (False, True):
            tree = self.allocated(f"w-{high_risk}")
            reviewer_id = f'rev-{high_risk}'
            self.scenario("review-ok", STUB_REVIEWER=reviewer_id, STUB_EVIDENCE="EV-1",
                          STUB_REVIEW_COMMIT=tree["start_commit"])
            worker.run_worker("reviewer", tree, "review", 60, author_worker_id="w1",
                              reviewer_id=reviewer_id, review_commit=tree["start_commit"],
                              evidence_id="EV-1", high_risk=high_risk)
            argv = json.loads(Path(self.env["STUB_ARGV"]).read_text())
            self.assertEqual(argv[argv.index("--provider") + 1], "openai-codex")
            self.assertEqual(argv[argv.index("--model") + 1], "gpt-6.2-sol")
            self.assertNotIn("anthropic", argv)
            self.assertNotIn("openai", [value for value in argv if value == "openai"])

    def test_reviewer_gets_no_tools_and_receives_its_evidence_brief(self):
        tree = self.allocated()
        self.reviewed(tree, "review-ok")
        argv = json.loads(Path(self.env["STUB_ARGV"]).read_text())
        self.assertIn("--no-tools", argv)
        self.assertNotIn("--tools", argv)
        brief = Path(self.env["STUB_PROMPT"]).read_text()
        self.assertIn("reviewer: rev1", brief)
        self.assertIn("evidence_id: EV-1", brief)
        self.assertIn(f"reviewed_commit: {self.base}", brief)


class LaunchBoundaries(Fixture):
    def test_launch_record_exists_and_classifies_the_process(self):
        tree = self.allocated()
        self.scenario("ship-ok")
        result = worker.run_worker("ship", tree, "p", 60, scope=("src",))
        record = worker.read_launch_record(self.repo, "w1")
        self.assertEqual(record["pid"], result["pid"])
        self.assertEqual(record["start_commit"], self.base)
        self.assertEqual(record["status"], "completed")
        self.assertEqual(record["provider"], "commandcode")
        self.assertEqual(worker.probe_process(record), "finished")
        self.assertEqual(worker.probe_process({"pid": 0}), "ambiguous")
        self.assertEqual(worker.probe_process({"pid": 999999, "finished": None}), "dead")
        # probe_process checks the process *group*; a test process may lead its own.
        self.assertIn(worker.probe_process({"pid": os.getpid()}), ("running", "dead"))

    def test_supervisor_refreshes_heartbeat_during_a_stalled_child(self):
        tree = self.allocated()
        self.scenario('timeout')
        boot = '668217b2-754c-4b19-8744-5a557e483992'
        beats = []
        write_record = worker._write_launch_record

        def record_write(path, record, **kwargs):
            write_record(path, record, **kwargs)
            if record['finished'] is None and record['pid'] is not None:
                beats.append(worker.read_launch_record(self.repo, 'w1'))

        with patch.object(worker, 'boot_id', return_value=boot, create=True), \
                patch.object(worker, 'HEARTBEAT_INTERVAL_NS', 30_000_000, create=True), \
                patch.object(worker, '_write_launch_record', side_effect=record_write):
            result = worker.run_worker('scout', tree, 'p', 1)
        self.assertEqual(result['status'], 'timeout')
        self.assertGreaterEqual(len(beats), 2)
        self.assertTrue(all(b['heartbeat_boot'] == boot and b['worker_id'] == 'w1'
                            and b['task_worktree'] == tree['path'] for b in beats))
        times = [b['heartbeat_ns'] for b in beats]
        self.assertEqual(times, sorted(set(times)))

    def test_interrupted_launch_record_replace_preserves_previous_heartbeat(self):
        path = worker.launch_record_path(self.repo, 'w1')
        previous = {'worker_id': 'w1', 'pid': 42, 'heartbeat_ns': 15,
                    'heartbeat_boot': '668217b2-754c-4b19-8744-5a557e483992'}
        worker._write_launch_record(path, previous)
        with patch.object(worker.os, 'replace', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                worker._write_launch_record(path, {**previous, 'heartbeat_ns': 30})
        self.assertEqual(worker.read_launch_record(self.repo, 'w1'), previous)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_launch_read_refuses_malformed_and_unbounded_records(self):
        path = worker.launch_record_path(self.repo, 'w1')
        for raw in (b'[]', b'\xff', b'{"worker_id":"w1","worker_id":"w2"}', b' ' * 100_000 + b'{}'):
            with self.subTest(size=len(raw)):
                path.write_bytes(raw)
                with self.assertRaises(worker.WorkerRefusal):
                    worker.read_launch_record(self.repo, 'w1')

    def test_launch_record_is_absent_for_a_refused_dispatch(self):
        tree = self.allocated()
        (Path(tree["path"]) / "a.txt").write_text("dirty\n")
        self.scenario("ship-ok")
        with self.assertRaises(worker.WorkerRefusal):
            worker.run_worker("ship", tree, "p", 60, scope=("src",))
        self.assertIsNone(worker.read_launch_record(self.repo, "w1"))

    def test_a_tool_event_invalidates_the_run(self):
        tree = self.allocated()
        self.scenario("ship-tools")
        result = worker.run_worker("ship", tree, "p", 60, scope=("src",))
        self.assertEqual(result["status"], "failed")
        self.assertIn("despite a no-tool launch", result["error"])
        self.assertEqual(result["tool_events"], ["bash"])
        self.assertEqual(result['tool_execution_count'], 1)
        self.assertIsNone(result["report"])
        self.assertEqual(worker.validate_worktree(self.repo, tree["path"])["commit"],
                         tree["start_commit"])

    def test_managed_ship_cannot_apply_after_recovery_quarantines_its_owner(self):
        cli = runpy.run_path(str(Path(__file__).with_name('shipwright')))
        store = cli['Store'](self.root / 'store')
        subprocess.run([sys.executable, str(Path(__file__).with_name('shipwright')),
                        '--store', str(store.root), 'init'], check=True, capture_output=True, timeout=10)
        with store.transaction():
            flow.store_plan(store, 'demo', str(self.repo), self.base, {
                'title': 'Fixture', 'concurrency': 1, 'tasks': [{
                    'id': 'a', 'description': 'Add scoped fixture', 'acceptance': ['valid'],
                    'dependencies': [], 'scope': ['src'], 'tests': [['true']],
                    'max_attempts': 2, 'timeout': 30,
                }],
            })
        with store.transaction():
            plan = flow.replay(store)[0]['demo']
            flow.append(store, 'plan-approved', 'demo', {'plan_sha': plan['plan_sha']})
        self.scenario('ship-ok')
        boot = '668217b2-754c-4b19-8744-5a557e483992'
        original_status = worker._status
        observed = []

        def status(path):
            if not observed:
                with store.transaction():
                    mandates, tasks, workers = flow.replay(store)
                    wid = tasks['demo.a']['worker']
                    launched = worker.read_launch_record(self.repo, wid)
                    if launched:
                        with patch.object(flow.time, 'monotonic_ns',
                                          return_value=launched['heartbeat_ns'] + worker.LEASE_NS):
                            observed.extend(flow.recover(store, mandates, tasks, workers))
            return original_status(path)

        with patch.object(worker, 'boot_id', return_value=boot), patch.object(worker, '_status', side_effect=status):
            result = flow.run_tick(store, 'demo')
        self.assertEqual(observed, ['demo.a'])
        self.assertEqual(result['state'], 'RECOVERY_REQUIRED')
        with store.transaction(read_only=True):
            owner = next(iter(flow.replay(store)[2].values()))
        directory = owner['worktree']['path']
        self.assertEqual(self.commit(directory), self.base)
        self.assertEqual(original_status(Path(directory)), [])
        inspection = self.root / 'inspection.txt'
        inspection.write_text('ps and /proc inspection: no writer, no session member, group empty\n')
        subprocess.run([sys.executable, str(Path(__file__).with_name('shipwright')), '--store', str(store.root),
                        'supervisor', 'confirm-stopped', 'demo.a', owner['id'],
                        '--evidence', str(inspection), '--retry'],
                       check=True, capture_output=True, timeout=10)
        with patch.object(flow.time, 'time', return_value=time.time() + 3):
            resumed = flow.run_tick(store, 'demo')
        self.assertEqual(resumed['state'], 'REVIEW_PENDING')
        self.assertEqual(self.commit(directory), self.base)

    def test_substituted_custody_marker_stays_held(self):
        marker = worker.custody_path(self.repo, 'w1')
        marker.parent.mkdir(parents=True, exist_ok=True)
        foreign = marker.with_name('foreign.json')
        foreign.write_text(json.dumps({'repo': str(Path(self.root) / 'other'), 'worker_id': 'w1'}))
        marker.symlink_to(foreign)
        with self.assertRaisesRegex(worker.WorkerRefusal, 'custody is held'):
            self.allocated()

    @unittest.skipUnless(sys.platform == 'linux', 'strict process snapshot requires Linux /proc')
    def test_unreadable_stat_entry_is_not_proof_of_quiescence(self):
        read = Path.read_bytes
        own_stat = Path(f'/proc/{os.getpid()}/stat')

        def fail_one(path, *args, **kwargs):
            if path == own_stat:
                raise PermissionError('fixture stat is unreadable')
            return read(path, *args, **kwargs)

        with patch.object(Path, 'read_bytes', fail_one):
            self.assertFalse(worker.process_backend.quiescent(os.getpid(), {}, settle=0))

    def test_non_quiescent_zero_exit_retains_custody_without_publishing(self):
        tree = self.allocated()
        self.scenario('scout')
        with patch.object(worker, '_quiescent', return_value=False):
            result = worker.run_worker('scout', tree, 'p', 60)
        self.assertEqual(result['exit_code'], 0)
        self.assertFalse(result['quiescent'])
        self.assertIsNone(result['report'])
        self.assertEqual([entry['worker_id'] for entry in worker.custody(tree['repo'])], ['w1'])

    def test_a_denied_tool_request_is_not_an_execution_start(self):
        tree = self.allocated()
        self.scenario('ship-tool-request-only')
        result = worker.run_worker('ship', tree, 'p', 60, scope=('src',))
        self.assertEqual(result['status'], 'failed')
        self.assertTrue(result['tool_events'])
        self.assertEqual(result['tool_execution_count'], 0)

    def test_oversized_worker_output_is_truncated_not_buffered(self):
        tree = self.allocated()
        self.scenario("flood")
        result = worker.run_worker("scout", tree, "p", 120)
        self.assertLessEqual(len(result["report_text"]), worker.TAIL)
        self.assertGreater(result["stdout_bytes"], 3_000_000)
        self.assertRegex(result["stdout_sha256"], r"^[0-9a-f]{64}$")
        # Raw capture never survives: only a digest and structured evidence do.
        workers_dir = self.root / "run" / "workers"
        self.assertEqual(
            sorted(path.name for path in workers_dir.iterdir()),
            ["w1.json"],
        )
        self.assertEqual(result['status'], 'output_limit')
        self.assertIsNone(result['usage'])

    def test_prompt_above_the_byte_cap_is_refused_before_launch(self):
        tree = self.allocated()
        with self.assertRaises(worker.WorkerRefusal):
            worker.run_worker("scout", tree, "x" * (worker.MAX_PROMPT_BYTES + 1), 60)
        self.assertFalse(Path(self.env["STUB_ARGV"]).exists())


class Planning(Fixture):
    def test_planner_returns_a_validated_task_graph(self):
        tree = self.allocated()
        self.scenario("plan")
        result = worker.run_worker("planner", tree, "plan the change", 60)
        self.assertEqual(result["status"], "completed", result["error"])
        plan = worker.parse_plan(result["report"])
        self.assertEqual(plan["title"], "runtime change")
        self.assertEqual(plan["concurrency"], 2)
        self.assertEqual([task["id"] for task in plan["tasks"]], ["t1"])
        self.assertEqual(plan["order"], ["t1"])
        self.assertEqual(result["plan"]["tasks"][0]["timeout"], 120)
        argv = json.loads(Path(self.env["STUB_ARGV"]).read_text())
        self.assertIn("--no-tools", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(result["provider"], "commandcode")

    def test_planner_cycle_is_refused_at_runtime(self):
        tree = self.allocated()
        self.scenario("plan-cycle")
        result = worker.run_worker("planner", tree, "plan", 60)
        self.assertEqual(result["status"], "failed")
        self.assertIn("cycle", result["error"])
        self.assertIsNone(result["plan"])

    def test_plan_shape_rules(self):
        def plan(**over):
            task = {"id": "a", "description": "d", "acceptance": ["x"], "dependencies": [],
                    "scope": ["src"], "tests": [["true"]], "max_attempts": 1, "timeout": 60}
            body = {"schema_version": 1, "title": "t", "concurrency": 1, "tasks": [task]}
            body.update(over)
            return body

        self.assertTrue(worker.parse_plan(plan())["tasks"])
        for broken in (
            plan(concurrency=0),
            plan(concurrency=99),
            plan(tasks=[]),
            plan(tasks=[{"id": "a"}]),
            plan(title=""),
            {"schema_version": 2, "title": "t", "concurrency": 1, "tasks": [{}]},
        ):
            with self.assertRaises(worker.WorkerRefusal, msg=str(broken)[:80]):
                worker.parse_plan(broken)
        base_task = plan()["tasks"][0]
        for field, value in (("scope", []), ("scope", ["../x"]), ("acceptance", []),
                             ("max_attempts", 9), ('timeout', 0), ("timeout", 99999),
                             ("dependencies", ["zzz"]), ("tests", [""])):
            task = {**base_task, field: value}
            with self.assertRaises(worker.WorkerRefusal, msg=f"{field}={value!r}"):
                worker.parse_plan(plan(tasks=[task]))
        duplicate = [base_task, dict(base_task)]
        with self.assertRaises(worker.WorkerRefusal):
            worker.parse_plan(plan(tasks=duplicate))


class Cli(Fixture):
    def test_cli_reports_json_and_exits_nonzero_on_refusal(self):
        script = Path(worker.__file__).resolve()
        ok = subprocess.run([sys.executable, str(script), "allocate", str(self.repo),
                             self.base, "cli1"], capture_output=True, text=True, env=os.environ)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(json.loads(ok.stdout)["branch"], "factory/cli1")
        plan = subprocess.run([sys.executable, str(script), "route", "planner"],
                             capture_output=True, text=True, env=os.environ)
        self.assertEqual(json.loads(plan.stdout)["model"], "deepseek/deepseek-v4.1-flash")
        bad = subprocess.run([sys.executable, str(script), "route", "nope"],
                             capture_output=True, text=True, env=os.environ)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("unknown role", bad.stderr)
        self.assertNotIn("Traceback", bad.stderr)


class Safety(unittest.TestCase):
    def test_paths_and_scope_validation(self):
        for path in ("/abs", "C:/abs", "a/../../b", ".git/config", "a//b", "a\\b", ""):
            with self.assertRaises(worker.WorkerRefusal, msg=path):
                worker._safe_rel(path, ())
        with self.assertRaises(worker.WorkerRefusal):
            worker._safe_rel("docs/x.md", ("src",))
        self.assertEqual(worker._safe_rel("src/x.py", ("src",)), "src/x.py")
        self.assertEqual(worker._safe_rel("src", ("src",)), "src")

    def test_symlinked_parent_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "real").mkdir()
            (root / "link").symlink_to(root / "real")
            with self.assertRaises(worker.WorkerRefusal):
                worker._within(root, "link/file.txt")

    def test_no_environment_value_is_echoed_into_evidence(self):
        secret = "sk-test-do-not-log"
        os.environ["SHIPWRIGHT_FAKE_SECRET"] = secret
        self.addCleanup(os.environ.pop, "SHIPWRIGHT_FAKE_SECRET", None)
        with self.assertRaises(worker.WorkerRefusal) as raised:
            worker.route("nope")
        self.assertNotIn(secret, str(raised.exception))


class HookAndLease(Fixture):
    """M1a: factory commit hooks, handover lease renewal and guard wiring."""

    BOOT = '668217b2-754c-4b19-8744-5a557e483992'

    def hook(self, seconds=0, extra=''):
        # post-commit pins core.hooksPath=/dev/null; --no-verify covers only pre-commit and commit-msg.
        script = f'#!/bin/sh\nsleep {seconds}\n{extra}\necho ran >> {self.root}/hook-ran\n'
        for name in ('pre-commit', 'post-commit'):
            path = self.repo / '.git' / 'hooks' / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(script)
            path.chmod(0o755)

    def hook_ran(self):
        return (self.root / 'hook-ran').exists()

    def managed(self):
        cli = runpy.run_path(str(Path(__file__).with_name('shipwright')))
        store = cli['Store'](self.root / 'store')
        subprocess.run([sys.executable, str(Path(__file__).with_name('shipwright')),
                        '--store', str(store.root), 'init'], check=True, capture_output=True, timeout=10)
        with store.transaction():
            flow.store_plan(store, 'demo', str(self.repo), self.base, {
                'title': 'Fixture', 'concurrency': 1, 'tasks': [{
                    'id': 'a', 'description': 'Add scoped fixture', 'acceptance': ['valid'],
                    'dependencies': [], 'scope': ['src'], 'tests': [['true']],
                    'max_attempts': 2, 'timeout': 90}]})
        with store.transaction():
            plan = flow.replay(store)[0]['demo']
            flow.append(store, 'plan-approved', 'demo', {'plan_sha': plan['plan_sha']})
        return store

    def test_t1_factory_commit_does_not_run_repository_hooks(self):
        self.hook(seconds=40)
        tree = self.allocated()
        self.scenario('ship-ok')
        started = time.monotonic()
        result = worker.run_worker('ship', tree, 'p', 60, scope=('src',))
        self.assertEqual(result['status'], 'completed', result.get('error'))
        self.assertFalse(self.hook_ran(), 'repository hook ran during the factory commit')
        self.assertNotEqual(result['commit'], self.base)
        self.assertLess(time.monotonic() - started, 20)

    def test_t2_concurrent_factory_read_is_not_blocked_by_the_commit(self):
        store = self.managed()
        self.hook(seconds=25)
        self.scenario('ship-ok')
        command = [sys.executable, str(Path(__file__).with_name('shipwright')),
                   '--store', str(store.root), 'worker', 'list']
        samples = []
        stop = threading.Event()

        def poll():
            while not stop.is_set():
                began = time.monotonic()
                run = subprocess.run(command, capture_output=True, text=True, timeout=120)
                samples.append((run.returncode, began, time.monotonic()))
                time.sleep(0.05)

        reader = threading.Thread(target=poll)
        reader.start()
        try:
            before = time.monotonic()
            result = flow.run_tick(store, 'demo')
            after = time.monotonic()
        finally:
            stop.set()
            reader.join(timeout=120)
        self.assertTrue(samples, 'the concurrent reader never ran')
        overlapped = [row for row in samples if row[1] < after and row[2] > before]
        self.assertTrue(overlapped, 'no read overlapped the factory commit window')
        worst = max(end - began for _, began, end in samples)
        self.assertLess(worst, 5, f'a read waited {worst:.1f}s behind the factory commit')
        self.assertTrue(all(code == 0 for code, _, _ in samples), samples)
        self.assertEqual(result['state'], 'REVIEW_PENDING', result)

    def test_t3_lease_is_renewed_once_at_handover(self):
        self.scenario('ship-ok')
        tree = self.allocated()
        start = 1_000_000_000_000
        seen = []

        def clock():
            seen.append(1)
            return start if len(seen) < 2 else start + 4_000_000_000

        writes = []
        locked = []
        original = worker._write_launch_record

        def spy(path, record, **kwargs):
            held = False
            probe = os.open(worker._lock_path(tree['git_dir']), os.O_RDWR)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                held = True
            finally:
                os.close(probe)
            writes.append((dict(record), held))
            return original(path, record, **kwargs)

        with patch.object(worker, 'boot_id', return_value=self.BOOT), \
                patch.object(time, 'monotonic_ns', side_effect=clock), \
                patch.object(worker, '_write_launch_record', side_effect=spy):
            result = worker.run_worker('ship', tree, 'p', 60, scope=('src',))
            final = worker.read_launch_record(self.repo, 'w1')
        self.assertEqual(result['status'], 'completed', result.get('error'))
        self.assertEqual(final['heartbeat_ns'], start + 4_000_000_000)
        self.assertIsInstance(final['finished'], str)
        # The handover write is the first one carrying a durable finish but no verdict yet.
        handover = [(record, held) for record, held in writes
                    if isinstance(record.get('finished'), str) and 'status' not in record]
        self.assertTrue(handover, 'no handover record was written')
        record, held = handover[0]
        self.assertEqual(record['heartbeat_ns'], start + 4_000_000_000)
        self.assertTrue(held, 'the handover record was written after the lock was released')

    def test_t4_expired_lease_is_never_renewed_at_handover(self):
        self.scenario('ship-ok')
        tree = self.allocated()
        start = 1_000_000_000_000
        seen = []

        def clock():
            seen.append(1)
            return start if len(seen) < 2 else start + 31_000_000_000

        with patch.object(worker, 'boot_id', return_value=self.BOOT), \
                patch.object(time, 'monotonic_ns', side_effect=clock):
            result = worker.run_worker('ship', tree, 'p', 60, scope=('src',))
            final = worker.read_launch_record(self.repo, 'w1')
            facts = {'path': tree['path'], 'branch': tree['branch'],
                     'start_commit': tree['start_commit']}
            observation = flow.observe_interruption(
                {'repo': str(self.repo)},
                {'id': 'w1', 'started': int(time.time()), 'worktree': facts}, 60)
        self.assertEqual(result['status'], 'completed', result.get('error'))
        self.assertEqual(final['heartbeat_ns'], start)
        self.assertIsNotNone(observation, 'an expired lease was reported as live')

    def test_t7_slow_repository_hook_does_not_cause_false_recovery(self):
        store = self.managed()
        self.hook(seconds=40)
        self.scenario('ship-ok')
        result = flow.run_tick(store, 'demo')
        self.assertEqual(result['state'], 'REVIEW_PENDING', result)
        self.assertFalse(self.hook_ran(), 'repository hook ran during the factory commit')

    def test_t8_hook_suppression_keeps_scope_and_clean_checks(self):
        # A hook that would dirty the worktree must not run, and scope refusal must still fire.
        self.hook(seconds=0, extra='echo sneaky > extra.txt')
        tree = self.allocated()
        self.scenario('ship-ok')
        committed = worker.run_worker('ship', tree, 'p', 60, scope=('src',))
        self.assertEqual(committed['status'], 'completed', committed.get('error'))
        self.assertFalse((Path(tree['path']) / 'extra.txt').exists())
        self.assertEqual(worker._status(Path(tree['path'])), [])
        self.assertFalse(self.hook_ran(), 'repository hook ran during the factory commit')
        other = self.allocated('w-scope')
        self.scenario('ship-scope')
        refused = worker.run_worker('ship', other, 'p', 60, scope=('src',))
        self.assertEqual(refused['status'], 'failed')
        self.assertIn('outside the assigned scope', refused['error'])
        self.assertEqual(worker._status(Path(other['path'])), [])


class ThirdProviderThroughTheWorker(Fixture):
    """A provider the core has never heard of, driven through the real worker and guard."""

    class Acme:
        name = 'acme-agent'
        billing = providers.Billing.INCLUDED_SUBSCRIPTION

        def discovery(self):
            return {'models': ['acme-1'], 'capabilities': {'supported': ['text'], 'unsupported': []}}

        def authenticate(self, *, directory=None):
            providers.oauth_credential('acme-agent', directory=directory)
            return {'account': 'acme-acct', 'mechanism': 'oauth'}

        def entitlement(self, *, directory=None, transport=None, now=None):
            return {'source': 'machine-verified', 'account': 'acme-acct', 'plan': 'acme-pro',
                    'cost': '0', 'verification_method': 'mock', 'included_only': True}

        def usage(self, *, directory=None, transport=None, now=None):
            return {'cost': '0', 'detail': {}}

        def runtime(self, model):
            return {'provider': 'acme-agent', 'extension': None, 'sandbox': 'none',
                    'argv': ['--tools', 'bash'], 'env': {'SHIPWRIGHT_TEST_SANDBOX': 'none'}}

    def setUp(self):
        super().setUp()
        self.guarded.stop()
        providers.register_adapter('acme-agent', self.Acme, replace=True)
        cfg = {'version': 1,
               'providers': {'acme-agent': {'adapter': 'acme-agent',
                                            'billing': 'included-subscription'}},
               'accounts': {'acme': {'provider': 'acme-agent', 'identity': 'acme-acct'}},
               'routes': {'scout': {'normal': {'provider': 'acme-agent', 'account': 'acme',
                                               'model': 'acme-1', 'capabilities': ['text'],
                                               'preflight': ['authenticate', 'entitlement']}}}}
        providers._REGISTRY = providers.Registry(cfg)
        self.addCleanup(providers.reset_registry)
        self.addCleanup(lambda: providers._ADAPTERS.pop('acme-agent', None))
        self.guarded.start()
        self.guarded.stop()

    def credential(self):
        (self.agent / 'auth.json').write_text(json.dumps(
            {'acme-agent': {'type': 'oauth', 'access': 'acme-secret-token', 'refresh': 'r'}}))

    def test_scout_runs_through_the_existing_worker_and_records_the_route_decision(self):
        self.credential()
        self.scenario('scout')
        result = worker.run_worker('scout', self.allocated(), 'p', 60)
        argv = json.loads(Path(self.env['STUB_ARGV']).read_text())
        self.assertEqual(argv[argv.index('--provider') + 1], 'acme-agent')
        self.assertEqual(argv[argv.index('--model') + 1], 'acme-1')
        self.assertIn('--no-tools', argv)
        self.assertNotIn('--tools', argv)
        self.assertNotIn('sandbox', json.dumps(argv))
        self.assertTrue(result['route']['dispatch_attempted'])
        self.assertEqual(result['status'], 'completed', result['error'])
        decision = result['route']
        self.assertEqual((decision['provider'], decision['adapter'], decision['model']),
                         ('acme-agent', 'acme-agent', 'acme-1'))
        self.assertEqual(decision['entitlement']['status'], 'verified')
        self.assertEqual(decision['entitlement']['plan'], 'acme-pro')
        self.assertNotIn('acme-secret-token', json.dumps(result))

    def test_missing_credential_refuses_before_any_launch_and_substitutes_nothing(self):
        self.scenario('scout')
        with self.assertRaises(Exception) as raised:
            worker.run_worker('scout', self.allocated(), 'p', 60)
        self.assertIn('no Pi credential store', str(raised.exception))
        self.assertFalse(Path(self.env['STUB_ARGV']).exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
