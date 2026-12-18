import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_experiment_plans as fixtures
from eevee.agents.session import NativeResult
from eevee.research import directions
from eevee.research.executor_feed import ExecutorFeed, initial_context
from eevee.research.store import RunStore


class ExecutorContinuity(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.SharedExperiments.setUp
    trial = fixtures.SharedExperiments.trial
    post = fixtures.SharedExperiments.post
    tools = fixtures.SharedExperiments.tools
    tool = fixtures.SharedExperiments.tool

    def run_state(self):
        return self.engine.lookup("run", "r")

    def connect(self, key, session):
        row = self.trial(key, user_revision=0)
        self.engine.live[key] = session
        self.engine.readers[key] = ("r", key)
        self.engine.executor_feeds[key] = ExecutorFeed(row, row["context"])
        return self.tools(key, True)

    async def test_delivery_ack_is_scoped_persistent_and_separate_from_native_acceptance(self):
        e = self.engine
        sent = AsyncMock()
        first = self.connect("a", SimpleNamespace(steer=sent))
        second = self.connect("b", SimpleNamespace(steer=AsyncMock(side_effect=RuntimeError("no active turn"))))
        delivery = await e.steer(self.run_state(), "Use only local inputs")
        self.assertEqual(delivery["executor_deliveries"], {"a": "sent", "b": "undelivered"})
        self.assertIn("[1]", sent.await_args.args[0])
        fallback = await self.tool(second, "tree_read", view="live")
        self.assertEqual(fallback["directions_to_ack"], [{"revision": 1, "message": "Use only local inputs"}])
        again = await self.tool(second, "tree_read", view="live")
        self.assertEqual(again["directions_to_ack"], [{"revision": 1}])
        for _ in range(2):
            self.assertEqual(await self.tool(first, "directions_ack", revisions=[1]), {"confirmed": [1]})
        targeted = await e.steer(self.run_state(), "Check the alternate path", audience=["a"])
        self.assertEqual(targeted["executor_deliveries"], {"a": "sent"})
        self.assertEqual((await self.post("b", operation="directions_ack", revisions=[1, 2])).status_code, 400)
        self.assertEqual((await self.post("coordinator", operation="directions_ack", revisions=[2])).status_code, 400)
        self.assertEqual(e.agent_view("r", view="live")["executor_deliveries"][0]["targets"],
                         {"a": "confirmed", "b": "offered"})
        with self.assertRaises(ValueError):
            await e.steer(self.run_state(), "do not store", audience=["unknown"])
        await e.steer(self.run_state(), "Future only", audience="future")
        await e.steer(self.run_state(), "Review privately", audience="coordinator")
        self.assertEqual(sent.await_count, 2)
        self.assertEqual(directions.assignment(self.run_state(), "c")["note_revisions"], [1, 3])
        self.assertEqual(directions.assignment(self.run_state(), "a")["note_revisions"], [1, 2, 3])
        history = await self.tool(second, "tree_read", view="directions")
        self.assertEqual([m["addressed_to_you"] for m in history["items"]], [True, False, False, False])
        db = RunStore(self.dir / "runs.sqlite3", read_only=True)
        self.addCleanup(db.db.close)
        self.assertEqual(db.get("executor_delivery", "r:1")["targets"], {"a": "confirmed", "b": "offered"})

    async def test_ack_before_native_response_is_not_downgraded(self):
        async def steer(message):
            await self.tool(tools, "directions_ack", revisions=[1])

        tools = self.connect("a", SimpleNamespace(steer=steer))
        result = await self.engine.steer(self.run_state(), "Changed request")
        self.assertEqual(result["executor_deliveries"], {"a": "confirmed"})

    async def test_live_session_steering_and_cleanup_for_both_providers(self):
        e = self.engine
        e.put("run", self.run_state() | {"secondary": {"provider": "claude", "ratio": 0.5}})
        ready = asyncio.Event()
        finish = asyncio.Event()
        sessions = {}

        @asynccontextmanager
        async def opener(options, events):
            key = Path(options.cwd).name
            token = options.mcp_stdio[-1]
            tools = self.tools(token, True)

            async def execute(prompt):
                sessions[key] = (options.cli, tools)
                if len(sessions) == 2:
                    ready.set()
                await finish.wait()
                return NativeResult(text="investigated")

            async def steer(signal):
                self.assertIn("[1]", signal)
                self.assertIn("Keep data local", signal)
                await self.tool(tools, "directions_ack", revisions=[1])

            yield SimpleNamespace(id=key, run=execute, steer=steer)

        e.opener = opener
        with patch("eevee.research.engine.cli", side_effect=lambda provider: provider):
            for i in (1, 2):
                e.delegate("r", f"Distinct task {i}", reason="compare", purpose="explore", deliverable="report")
            tasks = list(e.workers.values())
            await asyncio.wait_for(ready.wait(), 5)
            result = await e.steer(self.run_state(), "Keep data local")
            self.assertEqual({v[0] for v in sessions.values()}, {"codex", "claude"})
            self.assertEqual(result["executor_deliveries"], {key: "confirmed" for key in sessions})
            finish.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
        self.assertFalse(e.executor_feeds)
        self.assertEqual(len(e.state("r")["executor_deliveries"]), 1)
        self.assertTrue(all(row["status"] == "completed" for row in e.store.list("attempt", "r")))

    async def test_board_reconstructs_all_peers_and_preserves_matches(self):
        first = self.connect("a", SimpleNamespace())
        self.trial("b", title="other")
        self.engine.publish_plan("r", "b", fixtures.PLAN)
        start = await self.tool(first, "experiment_plan", intent=fixtures.PLAN)
        self.assertIn("intent", start["in_flight"][0])
        steady = await self.tool(first, "experiment_plans")
        self.assertTrue(steady["in_flight"][0]["unchanged"])
        self.assertNotIn("intent", steady["in_flight"][0])
        self.assertEqual(steady["matches"][0]["intent_ref"], "in_flight")
        full = await self.tool(first, "experiment_plans", detail=True)
        self.assertEqual(full["in_flight"], start["in_flight"])
        self.assertEqual(full["matches"][0]["intent"], fixtures.PLAN)
        missed = await self.tool(first, "experiment_plans", known_revisions={"b": 0})
        self.assertEqual(missed["in_flight"], full["in_flight"])
        self.engine.publish_plan("r", "b", fixtures.PLAN | {"conditions": "new condition"}, 1)
        changed = await self.tool(first, "experiment_plans")
        self.assertEqual(changed["in_flight"][0]["intent"]["conditions"], "new condition")
        self.trial("b", status="completed")
        self.assertEqual((await self.tool(first, "experiment_plans"))["departed"], ["b"])

    async def test_focused_evidence_preserves_originals_and_current_directions_on_demand(self):
        e = self.engine
        e.put("run", self.run_state() | {"notes": ["current instruction"]})
        tools = self.connect("working", SimpleNamespace())
        self.trial("old", status="completed", report="actual result", context={"user_directions": ["old instruction"]})
        e.review_attempt("r", "old", "learned", "doubt", "test it")
        short = await self.tool(tools, "hypothesis_evidence", attempt_id="old")
        self.assertNotIn("old instruction", str(short))
        for word in ("actual result", "learned", "doubt", "test it"):
            self.assertIn(word, str(short))
        original = await self.tool(tools, "hypothesis_evidence", attempt_id="old", detail=True)
        self.assertIn("old instruction", str(original))
        for view in ("overview", "decision"):
            summary = await self.tool(tools, "tree_read", view=view)
            self.assertNotIn("current instruction", str(summary))
            self.assertEqual(summary["run"]["note_revisions"], [1])
        self.assertIn("current instruction", str(await self.tool(tools, "tree_read", view="directions", revision=1)))

    async def test_independent_hypothesis_sees_new_direction_then_receives_full_basis(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        node = e.propose_hypothesis("r", "Measure latency", "prior recommendation", "matched test",
                                    direction_id="priority")
        entered, proceed = asyncio.Event(), asyncio.Event()
        prompts, replies = [], []

        @asynccontextmanager
        async def opener(options, events):
            token = options.mcp_stdio[-1]
            tools = self.tools(token, True)
            entered.set()
            await proceed.wait()

            async def execute(message):
                prompts.append(message)
                replies.append(await self.tool(tools, "experiment_plan", intent=fixtures.PLAN))
                return NativeResult(text="investigated")
            yield SimpleNamespace(id=Path(options.cwd).name, run=execute)

        e.opener = opener
        with patch("eevee.research.engine.cli", return_value="fake"):
            receipt = await self.tool(self.tools("coordinator", False), "hypothesis_run",
                                      hypothesis_id=node["id"], reason="consider alternatives",
                                      goal="Design a fresh test", independent=True, deliverable="report")
            task = e.workers[receipt["id"]]
            await asyncio.wait_for(entered.wait(), 3)
            await e.steer(self.run_state(), "Changed before login", audience="future")
            proceed.set()
            await asyncio.wait_for(task, 5)
        row = e.lookup("attempt", receipt["id"])
        self.assertEqual(row["status"], "completed", row.get("error"))
        self.assertEqual((row["user_revision"], row["started_user_revision"]), (0, 1))
        self.assertIn("Changed before login", prompts[0])
        self.assertIn("matched test", prompts[0])
        self.assertNotIn("prior recommendation", prompts[0])
        self.assertNotIn(fixtures.MAP["problem"], prompts[0])
        self.assertIn("prior recommendation", str(replies[0]["assignment_background"]))
        self.assertEqual(replies[0]["strategy"]["problem"], fixtures.MAP["problem"])
        self.assertFalse(e.executor_feeds)

    def test_reviewed_method_and_conditions_survive_without_replaying_speculative_plan(self):
        plan = {"revision": 4, "intent": {"mechanism": "intended", "conditions": "paired tests"}}
        row = {"plan": plan, "actual_method": "implemented", "review": {"doubt": "possible bug"}}
        ctx = {"problem": "shared premise", "strategy": {"problem": "shared premise"},
               "evidence": [row, {"plan": plan, "failure": {"error": "broken"}}]}
        data = initial_context(ctx)
        self.assertEqual(json.dumps(data).count("shared premise"), 1)
        self.assertEqual(data["evidence"][0]["plan"]["intent"], {"conditions": "paired tests"})
        self.assertEqual(data["evidence"][0]["actual_method"], "implemented")
        self.assertEqual(data["evidence"][0]["review"], row["review"])
        self.assertEqual(data["evidence"][1]["plan"], plan)
        self.assertIn("mechanism", row["plan"]["intent"])
