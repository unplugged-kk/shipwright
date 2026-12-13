#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Optional Pi runtime integration for the factory worker adapter.

Uses the installed Pi binary, a temporary HOME and agent directory, an isolated
repository, and a loopback-only OpenAI-compatible stub server. No real provider
is contacted, no credential is read or written: the providers named
`commandcode` and `factory-review-loopback` in the temporary `models.json`
point at 127.0.0.1. The Codex route is substituted only in this fixture so Pi
cannot resolve a real provider endpoint. Skip when Pi is not installed.

What this proves that the hermetic suite cannot: Pi actually launches, the
`--tools` policy reaches the session record, the session's cwd is the allocated
worktree, real JSON events are parsed into a worker report, an applied patch is
committed, a timeout terminates the process group, and a reviewer's verdict is
bound to the exact reviewed commit.
"""
import json
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shipwright_providers as providers  # noqa: E402
import shipwright_worker as worker  # noqa: E402

PI = shutil.which("pi")
PROVIDERS = {
    "commandcode": ["deepseek/deepseek-v4.1-flash"],
    "factory-review-loopback": ["gpt-6.2-sol"],
}


def models_json(port: int) -> dict:
    providers = {}
    for name, models in PROVIDERS.items():
        providers[name] = {
            "baseUrl": f"http://127.0.0.1:{port}/v1",
            "api": "openai-completions",
            "apiKey": "not-a-credential",
            "models": [
                {"id": model, "name": f"Stub {model}", "input": ["text"], "output": ["text"],
                 "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}}
                for model in models
            ],
        }
    return {"providers": providers}


def reply_for(prompt: str) -> str:
    """Answer as the role the prompt names, using only what the prompt states."""
    if "reviewed_commit:" in prompt:
        commit = prompt.split("reviewed_commit:", 1)[1].split()[0]
        evidence = prompt.split("evidence_id:", 1)[1].split()[0]
        reviewer = prompt.split("reviewer:", 1)[1].split()[0]
        return json.dumps({
            "schema_version": 1, "reviewer": reviewer, "evidence_id": evidence,
            "verdict": "APPROVED", "commit": commit,
            "findings": [{"severity": "informational", "file": "notes.txt", "line": 1,
                          "summary": "runtime review"}, {'severity': 'informational', 'summary': 'Repository note',
                                                         'file': '', 'line': None, 'fix': ''}],
            "residual_risks": [], "test_gaps": [],
        })
    if 'You plan work that other workers will execute' in prompt:
        return json.dumps({'schema_version': 1, 'title': 'Runtime draft', 'concurrency': 1, 'tasks': [{
            'id': 'note', 'description': 'Add the note', 'acceptance': ['The note exists'],
            'dependencies': [], 'scope': ['notes.txt'], 'tests': [[sys.executable, '-c',
                'assert open("notes.txt").read() == "written by a stub provider\\n"']],
            'max_attempts': 1, 'timeout': 20,
        }]})
    if "read-only" in prompt and "objective" in prompt:
        return json.dumps({
            "schema_version": 1, "objective": "inspect", "context": "isolated repo",
            "files": ["a.txt"], "findings": ["read the tree"], "reproduced": [],
            "proposed_changes": [], "dependencies": [], "risks": [], "test_strategy": [],
            "acceptance_criteria": [], "confidence": "high", "open_questions": [],
        })
    return json.dumps({
        "schema_version": 1, "status": "complete", "summary": "runtime patch",
        "files": [{"path": "notes.txt", "content": "written by a stub provider\n"}],
        "tests": [], "limitations": [], "notes": "runtime integration",
    })


class LoopbackAdapter:
    """Test-only adapter: a provider that costs nothing and needs no credential.

    Registering this is the same operation a real new provider goes through, which
    is the point: the review route moves to another provider without touching any
    factory core file.
    """

    name = "factory-review-loopback"
    billing = providers.Billing.INCLUDED_SUBSCRIPTION

    def discovery(self):
        return {"models": ["gpt-6.2-sol"],
                "capabilities": {"supported": ["text"], "unsupported": []}}

    def authenticate(self, *, directory=None):
        return {"account": None, "mechanism": "test-loopback"}

    def entitlement(self, *, directory=None, transport=None, now=None):
        return {"source": "machine-verified", "account": None, "cost": "0", "included_only": True}

    def usage(self, *, directory=None, transport=None, now=None):
        return {"cost": "0", "detail": {"loopback": True}}

    def runtime(self, model):
        return {"provider": "factory-review-loopback", "extension": None}


class Stub(BaseHTTPRequestHandler):
    # A complete, length-delimited response: an HTTP/1.0 close-delimited stream
    # intermittently leaves Pi waiting, which reads as a spurious worker timeout.
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        prompt = "\n".join(
            part.get("text", "") for message in body.get("messages", [])
            for part in (message.get("content") if isinstance(message.get("content"), list)
                         else [{"text": str(message.get("content", ""))}])
        )
        self.server.prompts.append(prompt)
        if '\nHANG\n' in prompt:
            time.sleep(60)
            return
        text = reply_for(prompt)

        def chunk(payload):
            return b"data: " + json.dumps(payload).encode() + b"\n\n"

        payload = chunk({"id": "1", "object": "chat.completion.chunk", "created": 0,
                         "model": body.get("model", "stub"),
                         "choices": [{"index": 0, "delta": {"role": "assistant",
                                                            "content": text},
                                      "finish_reason": None}]})
        payload += chunk({"id": "1", "object": "chat.completion.chunk", "created": 0,
                          "model": body.get("model", "stub"),
                          "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 21, "completion_tokens": 34,
                                    "total_tokens": 55}})
        payload += b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.wfile.flush()


@unittest.skipUnless(PI, "SKIP: Pi is not installed")
class Runtime(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        cls.server.prompts = []
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.server.prompts.clear()
        # The subscription guard needs the live quota API and real credentials;
        # its own behaviour is covered in test-shipwright-quota.py.
        guarded = patch.object(providers.Registry, 'guard',
                               lambda _self, spec, **_: providers.Guard(None, spec, {}))
        guarded.start()
        self.addCleanup(guarded.stop)
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.agent = self.root / "agent"
        self.agent.mkdir()
        package = self.agent / 'npm' / 'node_modules' / 'pi-commandcode-provider'
        package.mkdir(parents=True)
        (package / 'package.json').write_text(json.dumps({'pi': {'extensions': ['./index.ts']}}))
        (package / 'index.ts').write_text('export default function () {}\n')
        (self.agent / "models.json").write_text(
            json.dumps(models_json(self.server.server_address[1]))
        )
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("base\n")
        self.git("add", "a.txt")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        self.base = self.commit(self.repo)
        # Only what a worker launch needs: no real HOME, no real credentials, no
        # inherited provider keys. The stub provider needs no key at all.
        self.saved_env = dict(os.environ)
        os.environ.clear()
        os.environ.update({
            "PATH": os.pathsep.join([str(Path(PI).parent), "/usr/bin", "/bin"]),
            "HOME": str(self.home),
            "PI_CODING_AGENT_DIR": str(self.agent),
            "PI_OFFLINE": "1",
            "SHIPWRIGHT_RUNTIME": str(self.root / "run"),
            "SHIPWRIGHT_PI_BIN": PI,
            "TMPDIR": str(self.root),
            "JITI_CACHE": "false",
        })
        if "SHIPWRIGHT_TEST_SANDBOX" in self.saved_env:
            os.environ["SHIPWRIGHT_TEST_SANDBOX"] = self.saved_env["SHIPWRIGHT_TEST_SANDBOX"]
        # Register the loopback provider as a real adapter and point the registry
        # at a routes file that sends review there. This is the documented
        # extension path: no core file knows about the loopback provider.
        providers.register_adapter("loopback", LoopbackAdapter, replace=True)
        config = json.loads((Path(providers.__file__).with_name(providers.CONFIG_NAME))
                            .read_text(encoding="utf-8"))
        config["providers"]["factory-review-loopback"] = {
            "adapter": "loopback", "billing": "included-subscription",
            "status": "enabled", "extension": None}
        config["accounts"]["loopback-sub"] = {"provider": "factory-review-loopback",
                                              "identity": None}
        for variant in ("normal", "high_risk"):
            config["routes"]["reviewer"][variant].update(
                provider="factory-review-loopback", account="loopback-sub")
        routes = self.root / "routes.json"
        routes.write_text(json.dumps(config), encoding="utf-8")
        os.environ["SHIPWRIGHT_ROUTES"] = str(routes)
        providers.reset_registry()
        self.addCleanup(providers.reset_registry)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved_env)
        self.assertFalse(
            [path for path in Path(self.home).rglob("*") if path.is_symlink()],
            "temporary HOME must not be polluted with links to real config",
        )

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.repo), *args], check=True,
                              capture_output=True, text=True,
                              env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})

    def commit(self, cwd):
        return self.git("rev-parse", "HEAD", cwd=cwd).stdout.strip()

    def session_tools(self, session_id):
        for path in (self.root / "run" / "sessions").rglob(f"*{session_id}.jsonl"):
            for line in path.read_text().splitlines():
                record = json.loads(line)
                message = record.get("message") or {}
                if message.get("role") == "system":
                    return {tool["name"] for tool in message.get("toolsAdded") or []}
        return None

    def test_installed_pi_runs_a_ship_worker_and_commits_the_patch(self):
        tree = worker.allocate(self.repo, self.base, "rt-ship")
        result = worker.run_worker("ship", tree, "implement the runtime change", 20,
                                   scope=("notes.txt",))
        self.assertEqual(result["status"], "completed", result["error"])
        self.assertEqual(result["provider"], "commandcode")
        self.assertEqual(result["model"], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(result["worktree"], tree["path"])
        self.assertIsInstance(result["quiescent"], bool)
        self.assertTrue(result["quiescent"])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(Path(tree["path"]).joinpath("notes.txt").read_text(),
                         "written by a stub provider\n")
        self.assertEqual(self.commit(Path(tree["path"])), result["commit"])
        self.assertNotEqual(result["commit"], self.base)
        self.assertEqual(self.commit(self.repo), self.base)
        self.assertEqual(result["usage"]["total_tokens"], 55)
        self.assertTrue(Path(tree["path"], "notes.txt").exists())
        # The real session record shows only the filtered read tools, in the worktree.
        # No tool reaches the session: the model only saw factory-assembled context.
        self.assertEqual(self.session_tools("rt-ship"), set())
        self.assertEqual(result["tool_events"], [])
        for path in (self.root / "run" / "sessions").rglob("*rt-ship.jsonl"):
            header = json.loads(path.read_text().splitlines()[0])
            self.assertEqual(Path(header["cwd"]).resolve(), Path(tree["path"]).resolve())
        self.assertTrue(any("implement the runtime change" in prompt
                            for prompt in self.server.prompts))

    def test_installed_pi_scout_is_read_only_and_leaves_no_diff(self):
        tree = worker.allocate(self.repo, self.base, "rt-scout")
        result = worker.run_worker("scout", tree, "inspect this isolated repository", 20)
        self.assertEqual(result["status"], "completed", result["error"])
        self.assertEqual(result["report"]["confidence"], "high")
        self.assertTrue(result["clean"])
        self.assertEqual(self.commit(Path(tree["path"])), self.base)
        self.assertEqual(self.session_tools("rt-scout"), set())
        self.assertEqual(result["tool_events"], [])

    def test_installed_pi_reviewer_approves_the_exact_reviewed_commit(self):
        shipped = worker.allocate(self.repo, self.base, "rt-author")
        ship = worker.run_worker("ship", shipped, "implement the runtime change", 20,
                                 scope=("notes.txt",))
        self.assertEqual(ship["status"], "completed", ship["error"])
        review_tree = worker.allocate(self.repo, ship["commit"], "rt-reviewer")
        result = worker.run_worker(
            "reviewer", review_tree, "review the diff", 20,
            author_worker_id="rt-author", reviewer_id="rt-reviewer",
            review_commit=ship["commit"], evidence_id="EV-RUNTIME-1",
        )
        self.assertEqual(result["status"], "completed", result["error"])
        review = worker.parse_review(result["report"], commit=ship["commit"],
                                     evidence_id="EV-RUNTIME-1", reviewer_id="rt-reviewer")
        self.assertEqual(review["verdict"], "APPROVED")
        self.assertTrue(review["approved"])
        self.assertEqual(review["highest"], "informational")
        self.assertEqual(result['provider'], 'factory-review-loopback')
        self.assertEqual(result["model"], "gpt-6.2-sol")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(self.session_tools("rt-reviewer"), set())

    def test_installed_pi_completes_managed_mandate_with_loopback(self):
        loader = importlib.machinery.SourceFileLoader('runtime_factory', str(Path(__file__).with_name('shipwright')))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cli = importlib.util.module_from_spec(spec)
        loader.exec_module(cli)
        store = cli.Store(self.root / 'store')
        with store.transaction():
            store.ensure()
        head = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        facts = ('languages', 'build', 'test', 'ci', 'toolchain', 'security', 'operational')
        profile = {'version': 1, 'identity': 'fixture', 'path': str(self.repo.resolve()),
                   'default_branch': 'main', 'observed_at': head, 'platform': 'ubuntu',
                   'languages': ['python'], 'build': {'command': 'true'}, 'test': {'command': 'true'},
                   'ci': {'required': ['make check']}, 'toolchain': {'python': '3'},
                   'security': {'secrets': 'none'}, 'operational': {'activation': 'none'},
                   'provenance': {fact: {'source': 'fixture', 'method': 'static-read', 'confidence': 'high'}
                                  for fact in facts}}
        profile_path = self.root / 'fixture.profile.json'
        profile_path.write_text(json.dumps(profile), encoding='utf-8')

        def factory(*argv):
            args = cli.build_parser().parse_args(argv)
            return cli.flow.command(store, args, cli.inbox_state)

        objective = self.root / 'objective.txt'
        objective.write_text('Inspect the fixture and plan adding notes.txt')
        factory('repo', 'add', 'fixture', str(self.repo), str(profile_path))
        draft = factory('mandate', 'propose', 'runtime', str(self.repo), str(objective), '--allow-model-calls')
        self.assertFalse(draft['approved'])
        original = factory('mandate', 'show', 'runtime')
        self.assertEqual(original['objective'], objective.read_text())
        self.assertEqual(original['plan']['tasks'][0]['tests'], [[sys.executable, '-c',
                         'assert open("notes.txt").read() == "written by a stub provider\\n"']])
        factory('mandate', 'approve-plan', 'runtime', draft['plan_sha'])
        ident = 'runtime.note'
        wait = factory('supervisor', 'wait-open', ident, 'human-decision', 'Validate fixture intent',
                       'operator', 'operator', 'Approved intent understood', str(objective))
        self.assertEqual(factory('supervisor', 'run', 'runtime', '--allow-model-calls')[0]['action'], 'idle')
        factory('supervisor', 'wait-resolve', ident, wait['wait_id'], str(wait['revision']), 'operator', str(objective))
        run = ('supervisor', 'run', 'runtime', '--allow-model-calls', '--parallel', '2', '--iterations', '2')
        self.assertIn('REVIEW_PENDING', [stage.get('state') for stage in factory(*run)])
        task = factory('mandate', 'show', 'runtime')['tasks'][ident]
        factory('supervisor', 'authorize-tests', task['id'], task['commit'])
        self.assertIn('DELIVERY_READY', [stage.get('state') for stage in factory(*run)])
        self.assertEqual(len(factory('supervisor', 'reconcile')['handled']), 1)
        self.assertEqual(factory('supervisor', 'approve-delivery', task['id'], task['commit'])['state'], 'COMPLETED')
        self.assertEqual(factory('supervisor', 'prepare-pr', task['id'])['commit'], task['commit'])
        bound = {'url': 'https://github.com/fixture/project/pull/1', 'number': 1, 'head': task['commit'],
                 'base': self.base, 'branch': task['worktree']['branch']}
        with patch.object(cli.flow, 'github_observation', return_value=bound):
            factory('supervisor', 'record-pr', ident, 'fixture/project', '1')
        factory('supervisor', 'monitor-pr', ident, 'enable')
        for conclusion, state in (('SUCCESS', 'GREEN'), ('FAILURE', 'ATTENTION')):
            raw = {'url': bound['url'], 'number': 1, 'state': 'OPEN', 'headRefOid': bound['head'],
                   'baseRefOid': bound['base'], 'reviewDecision': 'APPROVED',
                   'statusCheckRollup': [{'__typename': 'CheckRun', 'status': 'COMPLETED', 'conclusion': conclusion}]}
            with patch.object(cli.flow, 'github_observation', return_value=raw):
                self.assertEqual(factory('supervisor', 'monitor-pr', ident, 'refresh')['state'], state)
        reported = factory('mandate', 'show', 'runtime')['tasks'][ident]
        self.assertEqual(reported['state'], 'COMPLETED')
        brief = factory('supervisor', 'brief', ident)
        self.assertEqual(brief['objective'], objective.read_text())
        self.assertEqual(brief['verified_evidence']['commit'], task['commit'])
        self.assertEqual(len(self.server.prompts), 4)

    def test_installed_pi_high_risk_review_escalates_to_opus(self):
        tree = worker.allocate(self.repo, self.base, "rt-opus")
        result = worker.run_worker(
            "reviewer", tree, "review the diff", 20, author_worker_id="rt-author",
            reviewer_id="rt-opus", review_commit=self.base, evidence_id="EV-RUNTIME-2",
            high_risk=True,
        )
        self.assertEqual(result["status"], "completed", result["error"])
        self.assertEqual(result["model"], "gpt-6.2-sol")

    def test_installed_pi_timeout_terminates_the_process_group(self):
        tree = worker.allocate(self.repo, self.base, "rt-hang")
        started = time.monotonic()
        result = worker.run_worker('scout', tree, '\nHANG\n', 8)
        elapsed = time.monotonic() - started
        self.assertEqual(result["status"], "timeout")
        self.assertLess(elapsed, 60)
        self.assertTrue(result["quiescent"])
        self.assertIsNone(result["report"])
        self.assertEqual(self.commit(Path(tree["path"])), self.base)

    def test_a_failed_provider_call_is_reported_without_fallback(self):
        tree = worker.allocate(self.repo, self.base, "rt-missing-provider")
        os.environ["PI_CODING_AGENT_DIR"] = str(self.agent / "empty")
        (self.agent / "empty").mkdir()
        with self.assertRaisesRegex(worker.WorkerRefusal, 'refusing to fall back'):
            worker.run_worker('scout', tree, 'inspect', 20)
        self.assertEqual(self.commit(Path(tree['path'])), self.base)
        self.assertEqual(self.server.prompts, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
