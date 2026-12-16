import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from mcp.shared.memory import create_connected_server_and_client_session

import test_experiment_plans as fixtures
from eevee.agents.session import NativeResult
from eevee.research import interaction
from eevee.research.engine import delivery
from eevee.run_bridge import Evaluation, operator_server


class ResearchDialogue(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.SharedExperiments.setUp
    trial = fixtures.SharedExperiments.trial
    post = fixtures.SharedExperiments.post
    tools = fixtures.SharedExperiments.tools
    tool = fixtures.SharedExperiments.tool

    async def asyncSetUp(self):
        self.engine.project = self.project.resolve()
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://eevee")
        self.addAsyncCleanup(client.aclose)
        token = (await client.post("/v1/channels", json={"provider": "codex"})).json()["channel"]
        client.headers["Authorization"] = f"Bearer {token}"
        binding = await client.post("/v1/bind", json={"session_id": "chat", "cwd": str(self.project)})
        binding.raise_for_status()
        self.ref = binding.json()["context_ref"]

        async def send(endpoint, **body):
            response = await client.post(endpoint, json=body)
            if response.status_code == 400:
                raise ValueError(response.json()["error"])
            response.raise_for_status()
            return response.json()

        async def events(_ref, after):
            for event in self.engine.store.events(self.engine.store.current("codex", "chat"), after):
                yield event

        self.operator = operator_server(SimpleNamespace(call=send, events=events))
        self.agent = self.tools("coordinator", False)
        self.enterContext(patch("eevee.research.engine.cli", return_value="fake"))
        self.engine.measure = AsyncMock(return_value={"score": 0.4, "summary": "measured after approval"})
        self.engine.put("run", self.run_state() | {"evaluation": None})

    def run_state(self, rid="r"):
        return self.engine.lookup("run", rid)

    async def interface(self, name, **kwargs):
        if name in ("research_start", "research_watch"):
            kwargs["ctx"] = SimpleNamespace(request_id="start-new", report_progress=AsyncMock())
        return await self.operator._tool_manager.get_tool(name).fn(self.ref, **kwargs)

    def respond_with(self, respond):
        @asynccontextmanager
        async def opener(options, events):
            yield SimpleNamespace(id="coordinator-session", run=respond, steer=AsyncMock(), interrupt=AsyncMock())
        self.engine.opener = opener

    async def wait_until(self, condition, rid="r"):
        async with asyncio.timeout(4):
            while not condition():
                self.assertNotEqual(self.run_state(rid)["status"], "failed", self.run_state(rid).get("error"))
                await asyncio.sleep(0.003)

    async def test_plan_revision_approval_and_deferred_baseline_through_interface(self):
        e, prompts = self.engine, []

        async def respond(prompt):
            prompts.append(prompt)
            if len(prompts) < 3:
                if len(prompts) == 1:
                    e.strategy_update(rid, fixtures.MAP)
                await self.tool(self.agent, "consult_user", kind="plan", summary=f"計画案{len(prompts)}",
                                revision=len(prompts), options=["A", "B"], recommendation="A", question="開始しますか？")
                return NativeResult()
            return NativeResult(stop_reason="interrupted")

        self.respond_with(respond)
        started = await self.interface("research_start", goal="Compare queue designs", every_attempts=10,
                                       evaluation=Evaluation(command="measure", mode="number"))
        rid = started["id"]
        e.agents["coordinator"] = rid
        task = e.tasks[rid]
        await self.wait_until(lambda: rid in e.waiting, rid)
        first = (await self.interface("research_watch"))["run"]["interaction"]["latest"]
        self.assertEqual(first["status"], "waiting")
        self.assertEqual(started["language"], "en")
        self.assertIn("English", prompts[0])
        self.assertNotIn("Japanese", prompts[0])
        self.assertIn("consult_user", prompts[0])
        with self.assertRaises(ValueError):
            e.delegate(rid, "train", reason="start")
        await self.interface("research_steer", message="Include the failure cases", reply_to=first["id"])
        await self.wait_until(lambda: len(prompts) == 2 and rid in e.waiting, rid)
        second = interaction.waiting(self.run_state(rid))
        self.assertIn("Include the failure cases", prompts[1])
        self.assertEqual(second["summary"], "計画案2")
        e.measure.assert_not_awaited()
        with self.assertRaises(ValueError):
            await self.interface("research_mode", mode="interactive", reply_to=first["id"])
        response = await self.interface("research_mode", mode="interactive", reply_to=second["id"])
        self.assertEqual(response["interaction"]["every_attempts"], 10)
        await asyncio.wait_for(task, 3)
        e.measure.assert_awaited_once()
        self.assertIn("measured after approval", prompts[2])
        self.assertIn("research mode: interactive", prompts[2])
        state = await self.interface("research_status", detail=True)
        self.assertEqual(state["run"]["id"], rid)
        self.assertEqual([row["status"] for row in state["consultations"]], ["revision_requested", "approved"])
        self.assertEqual(state["attempts"], [])

    async def test_live_switch_keeps_workers_and_plan_survives_pause(self):
        e, prompts = self.engine, []
        worker = asyncio.create_task(asyncio.Event().wait())
        self.trial("running")
        e.workers["running"] = worker
        e.strategy_update("r", fixtures.MAP)

        async def respond(prompt):
            prompts.append(prompt)
            if "research mode: plan" in prompt:
                e.consult("r", kind="plan", revision=2, summary="Next step", question="Start?", recommendation="A")
            return NativeResult()

        self.respond_with(respond)
        task = e.tasks["r"] = asyncio.create_task(e.coordinate("r"))
        await self.wait_until(lambda: "r" in e.waiting)
        await self.interface("research_mode", mode="interactive", every_attempts=3)
        await self.wait_until(lambda: len(prompts) == 2 and "r" in e.waiting)
        await self.interface("research_mode", mode="plan")
        await self.wait_until(lambda: interaction.waiting(self.run_state()))
        self.assertFalse(worker.done())
        self.assertEqual(self.run_state()["notes"], [])
        self.assertIn("research mode: interactive", prompts[1])
        self.assertIn("research mode: plan", prompts[2])
        await self.interface("research_control", action="pause")
        self.assertTrue(task.done())
        await self.interface("research_control", action="resume")
        await self.wait_until(lambda: "r" in e.waiting)
        self.assertEqual(len(prompts), 3)
        await self.interface("research_mode", mode="auto")
        await self.wait_until(lambda: len(prompts) > 3)
        self.assertIn("research mode: auto", prompts[3])
        self.assertEqual(len(e.store.list("attempt", "r")), 1)

    async def test_advisory_does_not_prevent_work_and_answer_is_scoped(self):
        e = self.engine
        await self.interface("research_mode", mode="interactive")
        advice = await self.tool(self.agent, "consult_user", kind="strategy", revision=1, summary="Reconsider",
                                 question="Which option?", options=["A", "B"], recommendation="B")
        self.assertEqual(advice["status"], "advisory")
        notice = await self.interface("research_watch")
        self.assertEqual(notice["consultation"]["id"], advice["id"])
        h = e.propose_hypothesis("r", "A", "why", "test")
        other = e.propose_hypothesis("r", "B", "why", "test")
        question = await self.tool(self.agent, "consult_user", kind="question", revision=1,
                                   summary="Data", question="Which units?", hypothesis_id=h["id"])
        self.assertEqual(question["status"], "open")
        with self.assertRaisesRegex(ValueError, "branch"):
            e.run_hypothesis("r", h["id"], "test")
        with patch.object(e, "execute", AsyncMock()):
            e.run_hypothesis("r", other["id"], "test")
            await self.interface("research_steer", message="Use seconds", reply_to=question["id"])
            self.assertEqual(self.run_state()["interaction"]["questions"], [])
            e.run_hypothesis("r", h["id"], "test")
            await asyncio.sleep(0)
        self.assertEqual(self.run_state()["notes"], ["Use seconds"])
        with self.assertRaises(ValueError):
            await self.interface("research_steer", message="stale", reply_to=question["id"])
        self.assertEqual(len(e.store.list("attempt", "r")), 2)

    async def test_count_review_gates_only_on_explicit_request(self):
        e = self.engine
        self.trial("old", status="failed")
        await self.interface("research_mode", mode="interactive", every_attempts=2, wait_for_review=True)
        self.trial("done", status="completed")
        self.assertIsNone(interaction.seconds_until_review(self.run_state(), self.tree_attempts()))
        self.trial("open")
        self.trial("failed", status="failed")
        self.assertEqual(interaction.seconds_until_review(self.run_state(), self.tree_attempts()), 0)
        with self.assertRaisesRegex(ValueError, "due"):
            e.delegate("r", "next", reason="test")
        review = await self.tool(self.agent, "consult_user", kind="strategy", summary="Comparison", revision=1,
                                 recommendation="A", question="continue?", evidence=["done", "failed"])
        self.assertEqual(review["status"], "waiting")
        await self.interface("research_steer", reply_to=review["id"], message="Run B")
        self.assertFalse(interaction.waiting(self.run_state()))
        self.assertIsNone(interaction.seconds_until_review(self.run_state(), self.tree_attempts()))
        self.assertNotIn("max_attempts", self.run_state())

    def tree_attempts(self):
        return self.engine.store.list("attempt", "r")

    async def test_timer_wakes_during_work_and_missing_tool_call_is_recovered(self):
        e, prompts = self.engine, []
        await self.interface("research_mode", mode="interactive", every_minutes=0.003, wait_for_review=True)
        e.strategy_update("r", fixtures.MAP)

        async def respond(prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                self.trial("working")
                e.workers["working"] = asyncio.create_task(asyncio.Event().wait())
            if len(prompts) > 2:
                return NativeResult(stop_reason="interrupted")
            return NativeResult(text="長時間の実験を継続中")

        self.respond_with(respond)
        task = e.tasks["r"] = asyncio.create_task(e.coordinate("r"))
        await self.wait_until(lambda: interaction.waiting(self.run_state()))
        self.assertEqual(len(prompts), 2)
        self.assertIn("scheduled strategy review is due", prompts[1])
        self.assertEqual(interaction.waiting(self.run_state())["summary"], "長時間の実験を継続中")
        self.assertFalse(e.workers["working"].done())
        await self.interface("research_mode", mode="auto")
        await asyncio.wait_for(task, 3)
        self.assertIn("research mode: auto", prompts[2])

    async def test_plan_scout_allowed_and_only_interface_changes_modes(self):
        e = self.engine
        await self.interface("research_mode", mode="plan")
        with patch.object(e, "execute", AsyncMock()):
            with self.assertRaisesRegex(ValueError, "Plan mode"):
                e.delegate("r", "test", reason="train", deliverable="candidate")
            e.delegate("r", "read papers", reason="inform map", deliverable="report", purpose="explore")
            await asyncio.sleep(0)
        self.assertEqual(len(self.tree_attempts()), 1)
        scout = self.tree_attempts()[0] | {"status": "completed", "report_sections": {"submitted": "candidate"}}
        self.assertEqual(delivery(scout), "report")
        e.readers["reader"] = ("r", self.tree_attempts()[0]["id"])
        for token in ("reader", "coordinator"):
            self.assertEqual((await self.post(token, operation="mode", mode="auto")).status_code, 400)
        self.assertEqual((await self.post("reader", operation="consult_user", kind="plan")).status_code, 400)
        with self.assertRaises(ValueError):
            await self.interface("research_mode", mode="auto", every_attempts=2)
        with self.assertRaises(ValueError):
            await self.interface("research_mode", mode="interactive", every_minutes=0)
        self.assertEqual(self.run_state()["interaction"]["mode"], "plan")

    async def test_nonblocking_periodic_review_reaches_watch_and_does_not_end_search(self):
        e, prompts = self.engine, []
        await self.interface("research_mode", mode="interactive", every_attempts=1)
        e.strategy_update("r", fixtures.MAP)

        async def respond(prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                self.trial("first", status="completed", report="report A")
            elif len(prompts) == 2:
                e.review_attempt("r", "first", "A", "verify A")
                e.consult("r", kind="strategy", revision=1, summary="Try B", recommendation="B",
                          question="Prioritize B?", evidence=["first"])
                self.trial("second", status="failed", error="report B")
            else:
                return NativeResult(stop_reason="interrupted")
            return NativeResult()

        self.respond_with(respond)
        await asyncio.wait_for(e.coordinate("r"), 4)
        self.assertEqual(len(prompts), 3)
        for prompt in prompts[1:]:
            self.assertIn("A scheduled strategy review is due now", prompt)
        self.assertIn("report B", prompts[-1])
        self.assertEqual(self.run_state()["interaction"]["latest"]["status"], "advisory")
        self.assertFalse(interaction.waiting(self.run_state()))
        self.assertEqual(len(self.tree_attempts()), 2)

    async def test_mode_only_change_cannot_lose_a_user_decision_or_apply_a_stale_plan(self):
        e = self.engine
        await self.interface("research_mode", mode="interactive")
        question = e.consult("r", kind="question", revision=1, summary="Confirm data", question="Which source?")
        await self.interface("research_mode", mode="auto")
        self.assertEqual(self.run_state()["interaction"]["questions"][0]["id"], question["id"])
        with self.assertRaisesRegex(ValueError, "mode changed"):
            e.consult("r", kind="strategy", revision=1, summary="late", recommendation="A", question="A?")
        self.assertEqual(self.run_state()["notes"], [])
        await self.interface("research_steer", message="Use source B", reply_to=question["id"])
        self.assertEqual(self.run_state()["interaction"]["questions"], [])

    async def test_review_wait_requires_a_reply_or_explicit_switch(self):
        await self.interface("research_mode", mode="interactive", wait_for_review=True)
        review = self.engine.consult("r", kind="strategy", revision=1, summary="Re-evaluate", recommendation="B",
                                     question="Try B?")
        await self.interface("research_steer", message="Keep the same split")
        self.assertEqual(interaction.waiting(self.run_state())["id"], review["id"])
        await self.interface("research_mode", mode="auto")
        self.assertFalse(interaction.waiting(self.run_state()))
        self.assertEqual(self.run_state()["notes"], ["Keep the same split"])

    async def test_mcp_clients_exchange_plan_and_switch_modes_on_one_run(self):
        async with (create_connected_server_and_client_session(self.operator) as ui,
                    create_connected_server_and_client_session(self.agent) as agent):
            tools = {tool.name: tool for tool in (await ui.list_tools()).tools}
            self.assertEqual(tools["research_start"].inputSchema["properties"]["mode"]["default"], "plan")
            self.assertNotIn("research_mode", {tool.name for tool in (await agent.list_tools()).tools})
            self.assertNotIn("consult_user", tools)

            def unpack(result):
                self.assertFalse(result.isError, result.content)
                return json.loads(result.content[0].text)

            async def call(name, **values):
                return unpack(await ui.call_tool(name, {"context_ref": self.ref, **values}))

            planned = await call("research_mode", mode="plan")
            revision = planned["interaction"]["revision"]
            request = await agent.call_tool("consult_user", dict(
                revision=revision, kind="plan", summary="まず計測条件を揃えます", options=["A", "B"],
                recommendation="A", question="この条件で進めますか？"))
            pending = (await call("research_watch"))["run"]["interaction"]["latest"]
            self.assertEqual(unpack(request)["id"], pending["id"])
            agreed = await call("research_mode", mode="interactive", reply_to=pending["id"],
                                every_attempts=10, every_minutes=30, wait_for_review=True)
            self.assertEqual(agreed["interaction"]["latest"]["status"], "approved")
            live = unpack(await agent.call_tool("tree_read", {"view": "live"}))
            self.assertEqual(live["interaction"]["every_minutes"], 30)
            self.assertEqual(live["interaction"]["every_attempts"], 10)
            self.assertTrue(live["interaction"]["wait_for_review"])
            await call("research_mode", mode="auto")
            run = (await call("research_status"))["run"]
            self.assertEqual(run["id"], "r")
            self.assertEqual(run["interaction"]["mode"], "auto")
            self.assertIsNone(run["interaction"]["every_attempts"])
            self.assertIsNone(run["interaction"]["every_minutes"])
            self.assertFalse(run["interaction"]["wait_for_review"])
