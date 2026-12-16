import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from eevee.agents.codex import codex_interaction, open_codex
from eevee.agents.permissions import approval_signature, interface_permissions, native_request
from eevee.agents.session import NativeResult, SessionOptions
from eevee.cli import codex_search_override
from eevee.evaluation.development import evaluation_contract_id
from eevee.research.engine import EXECUTOR_TOOLS, RunEngine
from eevee.research.prompts import coordinator_prompt
from eevee.research.tree import HypothesisTree
from eevee.run_bridge import Evaluation, coordinator_server
from eevee.run_service import Service


class StudyContextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.engine = RunEngine(self.project, self.root, self.root / "test.sock")
        self.addAsyncCleanup(self.engine.close)

    def test_native_preferences_survive_long_tool_output(self):
        log = self.root / "chat.jsonl"
        records = [
            {"type": "turn_context", "payload": {"cwd": str(self.project), "approval_policy": "on-request",
                "sandbox_policy": {"type": "workspace-write", "network_access": False}}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "方法を調査してください"}]}},
            {"type": "response_item", "payload": {"type": "function_call_output", "output": "長" * 400000}},
        ]
        log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in records))
        binding = {"web_search": codex_search_override(["--search"]), "transcript_path": str(log), "permission_mode": None}
        rules = interface_permissions("codex", binding, self.project)
        self.assertEqual((rules["sandbox"], rules["web_search"], rules["network"]), ("workspace-write", "live", False))
        self.assertEqual(native_request("codex", binding), "方法を調査してください")
        self.assertEqual(codex_search_override(["-c", 'web_search="disabled"']), "disabled")
        self.assertIsNone(codex_search_override(["--", "--search"]))

    async def test_search_setting_is_separate_from_command_network(self):
        configs = []

        @asynccontextmanager
        async def connect(_cli, config, _cwd, _env, _request):
            configs.extend(config)

            async def call(method, _params):
                if method == "account/read":
                    return {"account": {"type": "chatgpt"}}
                return {"thread": {"id": "mock"}}

            yield SimpleNamespace(call=call)

        with patch("eevee.agents.codex.CodexRPC.connect", connect):
            for mode in ("live", "disabled"):
                configs.clear()
                opts = SessionOptions("mock", str(self.project), {}, "", None, None, False, None,
                                      permissions={"sandbox": "workspace-write", "network": False, "web_search": mode})
                async with open_codex(opts, SimpleNamespace()):
                    self.assertIn(f'web_search="{mode}"', configs)
                    self.assertTrue(any("network={enabled=false}" in c for c in configs))

    async def test_codex_reviewer_and_workspace_on_start_and_resume(self):
        log = self.root / "chat.jsonl"
        log.write_text(json.dumps({"type": "turn_context", "payload": {
            "cwd": str(self.project), "approval_policy": "on-request", "approvals_reviewer": "auto_review",
            "sandbox_policy": {"type": "workspace-write", "network_access": False},
        }}))
        permissions = interface_permissions("codex", {"transcript_path": str(log)}, self.project)
        run = {"id": "r", "run_id": "r", "provider": "codex", "status": "running", "permissions": permissions}
        self.engine.put("run", run)
        self.engine.put("attempt", {"id": "a", "run_id": "r", "status": "running"})
        calls = []

        @asynccontextmanager
        async def connect(_cli, config, cwd, env, _request):
            self.assertEqual(env["UV_CACHE_DIR"], str(Path(cwd) / ".uv-cache"))
            self.assertTrue(any("network={enabled=false}" in c for c in config))

            async def call(method, params):
                if method == "account/read":
                    return {"account": {"type": "chatgpt"}}
                self.assertEqual(params["approvalsReviewer"], "auto_review")
                self.assertEqual(params["approvalPolicy"], "on-request")
                self.assertEqual(params["runtimeWorkspaceRoots"], [cwd])
                calls.append((method, cwd))
                return {"thread": {"id": "mock"}}

            yield SimpleNamespace(call=call)

        with patch("eevee.research.engine.cli", return_value="mock"), patch("eevee.agents.codex.CodexRPC.connect", connect):
            async with self.engine.session(run, self.project, "coordinator", resume_id="previous"):
                async with self.engine.session(run, self.root / "copy", "executor", attempt_id="a"):
                    pass
        self.assertEqual(calls, [("thread/resume", str(self.project)), ("thread/start", str(self.root / "copy"))])

    def test_remembered_command_ignores_request_time_but_respects_scope(self):
        command = "item/commandExecution/requestApproval"
        params = {"command": "uv run python evaluate.py", "cwd": str(self.project), "startedAtMs": 1}

        def signature(details, workspace=self.project, policy=None):
            return approval_signature(codex_interaction(command, details), workspace, policy or {})

        original = signature(params)
        self.assertIsNotNone(original)
        self.assertEqual(original, signature(params | {"startedAtMs": 2, "reason": "Retry"}))
        self.assertNotEqual(original, signature(params, workspace=self.root))
        self.assertNotEqual(original, signature(params, policy={"network": True}))
        self.assertNotEqual(original, signature(params | {"command": "uv run python other.py"}))
        self.assertNotEqual(original, signature(params | {"additionalPermissions": {"network": {"enabled": True}}}))
        human = codex_interaction("item/commandExecution/requestHumanApproval", params)
        self.assertIsNone(approval_signature(human, self.project, {}))

    async def test_no_hidden_deadline_and_legacy_contract(self):
        cfg = Evaluation(command="check", mode="number").model_dump(exclude_none=True)
        old = evaluation_contract_id(cfg, {})
        self.assertEqual(old, evaluation_contract_id(cfg | {"timeout_seconds": 300}, {}))
        with patch.object(self.engine, "coordinate", return_value=None):
            for name, options, expected in [("open", cfg, None), ("explicit", cfg | {"timeout_seconds": 17}, 17)]:
                run = self.engine.start("codex", name, "cmd", "Goal", None, options)
                self.assertEqual(run["evaluation"]["timeout_seconds"], expected)
                again = self.engine.start("codex", name, "cmd", "Goal", None, options)
                self.assertEqual(again["id"], run["id"])
                self.assertNotEqual(evaluation_contract_id(run["evaluation"], {}), old)
                await self.engine.tasks.pop(run["id"])

    async def test_scout_reads_other_branches_and_history_without_copying_reports(self):
        engine = self.engine
        payload = "DETAILED_WORK" * 5000
        (self.project / "model").write_text("base")
        base = engine.artifacts.save(self.project)
        (self.project / "model").write_text("changed")
        changed = engine.artifacts.save(self.project)
        run = {"id": "s", "run_id": "s", "provider": "codex", "status": "running", "baseline": base,
               "notes": [], "goal": "find alternatives", "evaluation": None, "model": None}
        engine.store.create(run, "codex", "chat", "start")
        branch = engine.propose_hypothesis("s", "First mechanism", "Evidence", "Test")["id"]
        trial = {"run_id": "s", "id": "trial", "hypothesis_id": branch, "status": "completed", "title": "one",
                 "report": payload, "report_sections": {"outcome": "Partial result", "work": payload},
                 "context": {"evidence": [payload]}, "base": base, "artifact": changed, "candidate_changed": True,
                 "parent": None, "goal": "test", "executor_seconds": 10}
        engine.put("attempt", trial)
        engine.review_attempt("s", "trial", "Partial result", "Uncertain", "Retry")
        engine.summarize_hypothesis("s", branch, "First branch", ["trial"], open_question="What about a joint fit?")
        engine.summarize_hypothesis("s", "s", "Older", ["trial"])
        engine.summarize_hypothesis("s", "s", "Study synthesis", ["trial"])
        engine.put("attempt", dict(trial, run_id="other", id="other"))
        child = engine.propose_hypothesis("s", "New direction", "Reason", "Check", parent_id=branch)["id"]
        tree = HypothesisTree(engine.store, engine.lookup("run", "s"))
        self.assertEqual(tree.starting_attempt(child)["id"], "trial")
        prompt = coordinator_prompt(run, tree.attempts, tree=tree, deciding=True)
        self.assertNotIn("DETAILED_WORK", prompt)
        self.assertIn("Study synthesis", prompt)
        self.assertNotIn("DETAILED_WORK", json.dumps(engine.state("s", detail=False)))
        self.assertIn(payload, json.dumps(engine.state("s")))
        seen = []

        @asynccontextmanager
        async def opener(options, _events):
            self.assertEqual(options.allowed_tools, EXECUTOR_TOOLS)
            self.assertEqual(Path(options.cwd, "model").read_text(), "base")
            token = options.mcp_stdio[-1]
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=Service(engine).app()),
                                         base_url="http://eevee", headers={"Authorization": f"Bearer {token}"}) as client:
                async def post(**kw):
                    return await client.post("/v1/agent", json=kw)

                async def dispatch(prompt):
                    self.assertIn("What about a joint fit?", prompt)
                    self.assertIn("Study synthesis", prompt)
                    self.assertIn("First branch", prompt)
                    self.assertNotIn("DETAILED_WORK", prompt)
                    self.assertNotIn("DETAILED_WORK", (await post(operation="tree")).text)
                    self.assertEqual((await post(operation="evidence", attempt_id="trial")).json()["attempt"]["report"], payload)
                    self.assertEqual((await post(operation="evidence", attempt_id="other")).status_code, 400)
                    self.assertEqual((await post(operation="hypothesis_run")).status_code, 400)
                    self.assertEqual(len((await post(operation="evidence")).json()["synthesis_history"]), 1)
                    self.assertEqual(len((await post(operation="evidence", include_history=True)).json()["synthesis_history"]), 2)
                    seen.append(token)
                    return NativeResult(text="investigated")
                yield SimpleNamespace(id="mock", run=dispatch)

        engine.opener = opener
        with patch("eevee.research.engine.cli", return_value="fake"):
            attempt = engine.run_hypothesis("s", child, "Explore", purpose="explore", from_baseline=True)
            await engine.workers[attempt["id"]]
        result = engine.lookup("attempt", attempt["id"])
        self.assertEqual(result["status"], "completed", result.get("error"))
        self.assertEqual(result["base"], base)
        self.assertEqual(len(seen), 1)
        self.assertNotIn(seen[0], engine.readers)
        tools = await coordinator_server(None, reader=True).list_tools()
        self.assertEqual({tool.name for tool in tools}, set(EXECUTOR_TOOLS))
