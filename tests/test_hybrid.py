import asyncio
import io
import json
import unittest
from contextlib import asynccontextmanager, redirect_stderr
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

import test_experiment_plans as fixtures
from eevee.agents.permissions import session_permissions
from eevee.agents.session import NativeResult, Usage
from eevee.cli import main
from eevee.research.engine import COORDINATOR, EXECUTOR_TOOLS
from eevee.research.prompts import coordinator_prompt
from eevee.research.routing import executor_assignment, secondary_config
from eevee.research.tree import HypothesisTree
from eevee.viewer.app import create_app


class HybridStartup(unittest.TestCase):
    def test_only_main_model_is_passed_to_interface(self):
        connection = MagicMock()
        client = connection.__enter__.return_value
        client.post.side_effect = lambda url, json: MagicMock(json=lambda: {"channel": "c", **json})
        with (patch("eevee.cli.shutil.which", side_effect=lambda p: "/bin/" + p),
              patch("eevee.cli.find_spec", return_value=object()),
              patch("eevee.cli.ensure_service", return_value="socket"),
              patch("eevee.cli.transport", return_value=connection),
              patch("eevee.cli.os.chdir"), patch("eevee.cli.os.execve") as launch):
            main(["--secondary", "claude", "--model", "model-A", "--secondary-model", "model-B"])
            self.assertEqual(client.post.call_args.kwargs["json"]["secondary"],
                             {"provider": "claude", "model": "model-B", "ratio": 0.2})
            executable, argv, _ = launch.call_args.args
            self.assertEqual(executable, "/bin/codex")
            self.assertEqual(argv[-2:], ["--model", "model-A"])
            self.assertNotIn("model-B", argv)
            main(["--secondary", "claude", "--secondary-permission-mode", "auto", "--compute-slots", "1"])
            settings = client.post.call_args.kwargs["json"]
            self.assertEqual(settings["secondary"]["permission_mode"], "auto")
            self.assertEqual(settings["compute_slots"], 1)
            self.assertNotIn("--permission-mode", launch.call_args.args[1])
            main(["--provider", "claude", "--secondary", "codex", "--secondary-ratio", "0"])
            self.assertEqual(launch.call_args.args[0], "/bin/claude")
            self.assertEqual(client.post.call_args.kwargs["json"]["secondary"]["ratio"], 0)
            client.post.side_effect = None
            client.post.return_value.json.return_value = {"channel": "legacy"}
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                main(["--secondary", "claude"])
            self.assertEqual(launch.call_count, 3)

    def test_invalid_settings_never_launch_a_service(self):
        with patch("eevee.cli.ensure_service") as service, redirect_stderr(io.StringIO()):
            for switches in [["--secondary", "codex"], ["--secondary-model", "other"], ["--secondary-ratio", "0"],
                             ["--secondary-permission-mode", "auto"], ["--compute-slots", "0"],
                             ["--secondary", "claude", "--secondary-permission-mode", "bypassPermissions"],
                             *[["--secondary", "claude", "--secondary-ratio", s] for s in ("nan", "-1", "1.1")]]:
                with self.subTest(switches=switches), self.assertRaises(SystemExit):
                    main(["--provider", "codex", *switches])
            with patch("eevee.cli.find_spec", return_value=None), self.assertRaises(SystemExit):
                main(["--provider", "codex", "--secondary", "claude"])
            service.assert_not_called()

    def test_no_native_bypass_is_copied_across_providers(self):
        policy = {"reviewer": "auto_review", "sandbox": "workspace-write", "roots": ["/other"]}
        self.assertEqual(session_permissions("codex", "claude", policy), {"mode": "auto"})
        self.assertEqual(session_permissions("codex", "claude", policy | {"reviewer": "user"}), {"mode": "default"})
        self.assertEqual(session_permissions("codex", "claude", policy, secondary_mode="default"), {"mode": "default"})
        readonly = policy | {"sandbox": "read-only"}
        self.assertEqual(session_permissions("codex", "claude", readonly, secondary_mode="auto"), {"mode": "plan"})
        with self.assertRaises(ValueError):
            secondary_config("codex", {"provider": "claude", "permission_mode": "bypassPermissions"})
        self.assertEqual(session_permissions("codex", "claude", {"sandbox": "danger-full-access"}), {"mode": "default"})
        self.assertEqual(session_permissions("codex", "claude", {"sandbox": "read-only"}), {"mode": "plan"})
        self.assertEqual(session_permissions("claude", "codex", {"mode": "plan"})["sandbox"], "read-only")
        self.assertEqual(session_permissions("claude", "codex", {"mode": "bypassPermissions"})["sandbox"],
                         "workspace-write")


class HybridStudy(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.SharedExperiments.setUp
    tools = fixtures.SharedExperiments.tools
    tool = fixtures.SharedExperiments.tool
    post = fixtures.SharedExperiments.post
    trial = fixtures.SharedExperiments.trial

    def configure(self, primary="codex", **settings):
        other = "claude" if primary == "codex" else "codex"
        run = self.engine.lookup("run", "r") | {
            "provider": primary, "model": "main-model",
            "secondary": secondary_config(primary, {"provider": other, **settings})}
        self.engine.put("run", run)
        return run

    async def test_channel_start_and_resume_reuse_the_original_configuration(self):
        engine = self.engine
        engine.project = self.project.resolve()
        engine.coordinate = AsyncMock()
        settings = {"provider": "claude", "model": "main", "secondary": {"provider": "codex", "ratio": 0.35},
                    "compute_slots": 2}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://eevee") as client:
            channel = (await client.post("/v1/channels", json=settings)).json()
            client.headers["Authorization"] = "Bearer " + channel["channel"]
            ref = (await client.post("/v1/bind", json={"session_id": "abc", "cwd": str(self.project)})).json()
            request = dict(operation="start", context_ref=ref["context_ref"], goal="New study", command_id="cmd")
            started = (await client.post("/v1/interface", json=request)).json()
            self.assertEqual(started["secondary"], channel["secondary"])
            self.assertEqual(started["compute_slots"], 2)
            self.assertEqual(started["secondary"]["ratio"], 0.35)
            self.assertEqual((await client.post("/v1/interface", json=request)).json()["id"], started["id"])
            key = started["id"]
            await engine.tasks.pop(key)
            engine.put("run", started | {"status": "paused"})
            await engine.control(key, "resume", model="changed")
            await engine.tasks.pop(key)
            resumed = engine.lookup("run", key)
            self.assertEqual(resumed["model"], "main")
            self.assertEqual(resumed["compute_slots"], 2)
            self.assertEqual(resumed["secondary"], started["secondary"])

    async def test_queued_share_fresh_directions_affinity_and_no_agent_for_reproduction(self):
        engine = self.engine
        run = self.configure()
        engine.execute = AsyncMock()
        normal = dict(goal="test", reason="useful", deliverable="report")
        first = engine.delegate("r", **normal, request_id="one")
        self.assertEqual(engine.delegate("r", **normal, request_id="one")["id"], first["id"])
        batch = [first] + [engine.delegate("r", **normal) for _ in range(9)]
        self.assertEqual([i for i, t in enumerate(batch, 1) if t["provider"] == "claude"], [5, 10])
        await asyncio.gather(*engine.workers.values())
        engine.workers.clear()
        self.trial("rep", verification={"kind": "reproduction"})
        tree = HypothesisTree(engine.store, run)
        self.assertEqual(executor_assignment(run, tree, {"verification": {"kind": "reproduction"}}, None), {})
        self.assertEqual(executor_assignment(run, tree, {}, None)["provider"], "codex")
        self.trial("failure", status="failed", provider="codex")
        self.trial("new", provider="codex")
        tree = HypothesisTree(engine.store, run)
        self.assertEqual(executor_assignment(run, tree, {"direction_id": "fresh"}, None)["provider"], "claude")
        self.assertEqual(executor_assignment(run, tree, {}, "challenge")["routing_reason"], "independent")
        self.assertEqual(executor_assignment(run, tree, {}, None)["provider"], "codex")
        source = {"parent": batch[-1]["id"]}
        self.assertEqual(executor_assignment(run, tree, source, "repair")["provider"], "claude")
        engine.resume_unsent(run, tree)
        await asyncio.gather(*engine.workers.values())
        resumed = [call.args[0] for call in engine.execute.await_args_list[10:]]
        self.assertEqual([a["provider"] for a in resumed], [a["provider"] for a in batch])

    async def test_long_chains_keep_a_soft_target_without_forcing_extra_dispatches(self):
        run = self.configure()
        tree = HypothesisTree(self.engine.store, run)
        parent = None
        for i in range(100):
            route = executor_assignment(run, tree, {"parent": parent}, "refine")
            parent = str(i)
            tree.by_attempt[parent] = route
            tree.attempts.append(route)
        self.assertIn(sum(a["provider"] == "claude" for a in tree.attempts), range(19, 22))
        self.assertEqual(len(self.engine.store.list("attempt", "r")), 0)

    async def test_same_coordinator_receives_consultation_and_dispatches_follow_up(self):
        e = self.engine
        run = self.configure("claude", ratio=0) | {"model": None, "evaluation": None}
        e.put("run", run)
        e.strategy_update("r", fixtures.MAP)
        sessions, turns = [], []

        @asynccontextmanager
        async def opener(options, events):
            sessions.append((options.cli, options.model))
            key = options.mcp_stdio[-1]
            is_main = options.allowed_tools == COORDINATOR

            async def respond(prompt):
                if not is_main:
                    if options.cli == "codex":
                        return NativeResult(text='{"submitted":"report","proposals":["受付先を分割する"]}',
                                            usage=Usage(7, 2))
                    return NativeResult(text='{"submitted":"report","outcome":"分割の効果を確認した"}',
                                        usage=Usage(4, 2))
                turns.append(prompt)
                if len(turns) == 1:
                    events.model_resolved("claude-native")
                    await self.tool(self.tools(key, False), "delegate", goal="見落としを探す",
                                    reason="手詰まり", purpose="strategy_review")
                elif len(turns) == 2:
                    await self.tool(self.tools(key, False), "delegate", goal="受付先を分けた効果を調べる",
                                    reason="混雑する原因を切り分ける", deliverable="report")
                else:
                    return NativeResult(stop_reason="interrupted")
                return NativeResult(usage=Usage(5, 1))

            yield SimpleNamespace(id=key, model=options.model, run=respond)

        e.opener = opener
        with patch("eevee.research.engine.cli", side_effect=lambda p: p):
            await asyncio.wait_for(e.coordinate("r"), 10)
        current = e.lookup("run", "r")
        self.assertEqual(current["status"], "paused", current.get("error"))
        self.assertEqual(sessions, [("claude", None), ("codex", None), ("claude", "claude-native")])
        self.assertIn("受付先を分割する", turns[1])
        self.assertIn("分割の効果を確認した", turns[2])
        self.assertEqual(current["resolved_models"], {"claude": "claude-native"})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.project)),
                                     base_url="http://127.0.0.1") as client:
            usage = (await client.get("/api/studies/r")).json()["usage"]
        self.assertEqual(usage["providers"]["claude"]["input_tokens"], 14)
        self.assertEqual(usage["providers"]["codex"]["input_tokens"], 7)
        self.assertEqual(usage["total"]["input_tokens"], 21)

    async def test_advice_uses_real_mcp_flow_and_is_never_scored(self):
        e = self.engine
        run = self.configure(ratio=0, model="other-model")
        e.strategy_update("r", fixtures.MAP)
        e.measure = AsyncMock()
        calls = []

        @asynccontextmanager
        async def opener(options, events):
            async def respond(prompt):
                calls.append((options, prompt))
                # Simulate an erroneous candidate submission by the adviser.
                return NativeResult(text=json.dumps({"submitted": "candidate", "outcome": "混雑に偏りがある",
                                                     "limitations": "時間帯によって異なる", "proposals": ["流量を調節する"]}),
                                    model="resolved-other", usage=Usage(32, 8, 16))
            yield SimpleNamespace(id="thread-" + options.cli, run=respond, model=options.model)

        e.opener = opener
        coordinator = self.tools("coordinator", False)
        with patch("eevee.research.engine.cli", side_effect=lambda p: p):
            async with e.session(run, self.project, "coordinator"):
                args = dict(goal="他にどんな手があるか", purpose="strategy_review", reason="同じ手法に偏った", request_id="ask")
                receipt = await self.tool(coordinator, "delegate", **args)
                self.assertEqual(receipt["provider"], "claude")
                self.assertEqual(receipt["deliverable"], "report")
                await asyncio.gather(*list(e.workers.values()))
                retry = await self.tool(coordinator, "delegate", **args)
                self.assertEqual(retry["id"], receipt["id"])
                self.assertEqual(e.live["r"].model, "main-model")
        self.assertEqual(len(calls), 1)
        options, prompt = calls[0]
        self.assertEqual((options.cli, options.model, options.allowed_tools), ("claude", "other-model", EXECUTOR_TOOLS))
        for text in ["待ち行列理論", "investment", "stagnation", "independent strategic opinion", "tree_read"]:
            self.assertIn(text, prompt)
        e.measure.assert_not_awaited()
        tree = HypothesisTree(e.store, run)
        self.assertEqual(tree.attempts[0]["delivered"], "report")
        self.assertFalse(tree.submissions)
        self.assertEqual(executor_assignment(run, tree, {}, "explore")["provider"], "codex")
        prompt = coordinator_prompt(run, tree.attempts, tree=tree, deciding=True)
        self.assertIn("流量を調節する", prompt)
        self.assertIn("Last strategy review", prompt)
        await self.tool(coordinator, "review_attempt", attempt_id=receipt["id"], finding="混雑を再現できた")
        state = (await self.tool(coordinator, "tree_read", view="decision"))["strategy"]
        proposal = state["unconsidered"][0]["id"]
        change = dict(change_id="after", previous=state["version"], evidence_through=state["evidence_through"],
                      decisions=[dict(id="choice", choose="調節を試す", reason="偏りを解消できる可能性がある",
                                      proposals=[proposal], disposition="pursue")])
        await self.tool(coordinator, "strategy_update", change=change)
        self.assertFalse(e.state("r")["strategy"]["unconsidered"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.project)),
                                     base_url="http://127.0.0.1") as client:
            model = (await client.get("/api/studies/r")).json()
            self.assertEqual(model["run"]["secondary"]["ratio"], 0)
            self.assertEqual(model["attempts"][0]["model"], "resolved-other")
            self.assertEqual(model["attempts"][0]["routing_reason"], "strategy_review")
            self.assertEqual(model["attempts"][0]["advice"][0]["decision"]["reason"], "偏りを解消できる可能性がある")
            self.assertEqual(model["usage"]["providers"]["claude"]["cache_read_tokens"], 16)

    async def test_claude_coordinator_does_not_leak_model_or_permissions_to_codex(self):
        e = self.engine
        run = self.configure("claude", ratio=1) | {"permissions": {"mode": "acceptEdits"}}
        e.put("run", run)
        calls = []

        @asynccontextmanager
        async def opener(options, events):
            calls.append(options)
            async def respond(prompt):
                return NativeResult(text='{"submitted":"report"}', model="codex-default", usage=Usage(8, 2))
            yield SimpleNamespace(id=options.cli, model=options.model or "codex-default", run=respond)

        e.opener = opener
        with patch("eevee.research.engine.cli", side_effect=lambda p: p):
            async with e.session(run, self.project, "coordinator") as main_session:
                for _ in range(2):
                    task = e.delegate("r", "investigate", reason="new approach")
                    await e.workers[task["id"]]
                    self.assertEqual(e.live["r"].id, main_session.id)
        self.assertEqual([o.cli for o in calls], ["claude", "codex", "codex"])
        self.assertEqual([o.model for o in calls], ["main-model", None, "codex-default"])
        self.assertIn("strategy_review", calls[0].system)
        self.assertEqual(calls[0].allowed_tools, COORDINATOR)
        self.assertEqual(calls[0].permissions, {"mode": "acceptEdits"})
        self.assertEqual(calls[1].permissions["reviewer"], "auto_review")
        self.assertNotIn("mode", calls[1].permissions)
        self.assertEqual(calls[1].env["ANTHROPIC_API_KEY"], "")
        self.assertEqual(calls[1].env["OPENAI_API_KEY"], "")
