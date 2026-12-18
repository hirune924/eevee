import asyncio
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_experiment_plans as fixtures
from eevee.agents.claude import ClaudeSession
from eevee.agents.codex import CodexSession
from eevee.agents.session import ContextWindow, NativeResult, SessionEvents, Usage
from eevee.research.compaction import Compaction
from eevee.research.context import DecisionFeed
from eevee.research.prompts import coordinator_prompt
from eevee.research.tree import HypothesisTree
from eevee.research.usage import MeteredSession, study_usage


class Continuity(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.SharedExperiments.setUp
    trial = fixtures.SharedExperiments.trial
    post = fixtures.SharedExperiments.post
    tools = fixtures.SharedExperiments.tools
    tool = fixtures.SharedExperiments.tool

    def tree(self):
        return HypothesisTree(self.engine.store, self.engine.lookup("run", "r"))

    def render(self, feed=None):
        tree = self.tree()
        return coordinator_prompt(tree.run, [], tree=tree, deciding=True, feed=feed or DecisionFeed())

    async def test_live_receipts_survive_turn_boundary_without_suppressing_unsent_directions(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        e.put("run", self.tree().run | {"evaluation": None})
        prompts, signals, deliveries = [], [], []
        sent = asyncio.Event()

        async def steer(signal):
            if "[1]" in signal:
                raise RuntimeError("no active turn")
            signals.append(signal)
            sent.set()
            await asyncio.sleep(0.01)  # The native turn finishes before the acknowledgement.

        async def run(prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                self.assertEqual(await e.steer(self.tree().run, "queued only"), {"status": "saved"})
                deliveries.append(asyncio.create_task(e.steer(self.tree().run, "repeatable request")))
                await sent.wait()
                return NativeResult()
            if len(prompts) == 2:
                self.assertEqual(await deliveries[0], {"status": "delivered"})
                e.directions_update("r", 0, 2, [], "Both apply")
                e.put("run", self.tree().run | {"notes": [*self.tree().run["notes"], "repeatable request"]})
                return NativeResult()
            return NativeResult(stop_reason="interrupted")

        @asynccontextmanager
        async def opener(options, events):
            yield SimpleNamespace(id="main", run=run, steer=steer)

        e.opener = opener
        with patch("eevee.research.engine.cli", return_value="fake"):
            await asyncio.wait_for(e.coordinate("r"), timeout=5)
        self.assertEqual(len(prompts), 3)
        self.assertIn("[2] repeatable request", signals[0])
        self.assertIn("[1] queued only", prompts[1])
        self.assertIn("Review revisions 1–2", prompts[1])
        self.assertNotIn("repeatable request", prompts[1])
        self.assertIn("[3] repeatable request", prompts[2])
        self.assertNotIn("queued only", prompts[2])
        self.assertFalse(e.feeds)

    async def test_policy_restoration_and_exact_direction_reads(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        tools = self.tools("coordinator", False)
        request = "Investigate the tail latency of online requests."
        notes = ["Original focus on throughput", "Correction: prioritize tail latency above throughput"]
        e.put("run", self.tree().run | {"goal": "Plan\n" + request, "user_request": request, "notes": notes})
        feed = DecisionFeed()
        first = self.render(feed)
        self.assertEqual(first.count(request), 1)
        policy = "Prioritize high percentiles [2]"
        await self.tool(tools, "directions_update", previous=0, through=2, retire=[1], reason="corrected", policy=policy)
        steady = self.render(feed)
        self.assertNotIn(request, steady)
        self.assertIn("no longer active: [1]", steady)
        e.put("run", self.tree().run | {"notes": [*notes, "new condition"]})
        feed.after_compaction()
        restored = self.render(feed)
        self.assertIn(policy, restored)
        self.assertIn("[3] new condition", restored)
        for original in [request, *notes]:
            self.assertNotIn(original, restored)
        for i, status in enumerate(["retired", "active", "unreviewed"], 1):
            original = await self.tool(tools, "tree_read", view="directions", revision=i)
            self.assertEqual(original, {"revision": i, "message": self.tree().run["notes"][i - 1], "status": status})
        objective = await self.tool(tools, "tree_read", view="directions", revision=0)
        self.assertEqual(objective["user_request"], request)
        for revision in (-1, 4, True):
            with self.assertRaises(ValueError):
                e.agent_view("r", view="directions", revision=revision)
        self.assertNotIn("new condition", self.render(feed))
        resumed = self.render()
        self.assertIn(notes[1], resumed)
        self.assertNotIn(notes[0], resumed)
        self.assertIn(request, resumed)

    def test_legacy_review_and_unchanged_plans_after_compaction(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        self.trial("active", title="latency test")
        e.publish_plan("r", "active", fixtures.PLAN)
        note = "Measure end to end latency including queue time"
        e.put("run", self.tree().run | {"notes": [note]})
        feed = DecisionFeed()
        self.assertIn(note, self.render(feed))
        e.directions_update("r", 0, 1, [], "Include queue time")
        feed.after_compaction()
        restored = self.render(feed)
        self.assertIn("[1] Include queue time", restored)
        self.assertNotIn(note, restored)
        self.assertIn("latency test", restored)
        self.assertNotIn(fixtures.PLAN["mechanism"], restored)
        self.assertNotIn("Include queue time", self.render(feed))
        e.put("run", self.tree().run | {"notes": [note, "Check the 99th percentile"]})
        e.directions_update("r", 1, 2, [1], "Drop queue time")
        feed.after_compaction()
        updated = self.render(feed)
        self.assertNotIn("Include queue time", updated)
        self.assertNotIn("Drop queue time", updated)
        self.assertIn("[2] Check the 99th percentile", updated)

    async def test_compact_replays_unreviewed_live_instruction_and_missing_objective(self):
        e = self.engine
        e.put("run", self.tree().run | {"goal": "Measure latency under load"})
        feed = e.feeds["r"] = DecisionFeed()
        e.live["r"] = SimpleNamespace(steer=AsyncMock())
        self.render(feed)
        await e.steer(self.tree().run, "Use the production workload")
        self.assertNotIn("Use the production workload", self.render(feed))
        feed.after_compaction()
        restored = self.render(feed)
        self.assertIn("Measure latency under load", restored)
        self.assertIn("[1] Use the production workload", restored)
        self.assertNotIn("Use the production workload", self.render(feed))
        e.live.pop("r")
        e.feeds.pop("r")

    async def test_active_directions_only_and_recoverable_originals(self):
        e = self.engine
        notes = ["Use held-out validation"] + [f"Replace parameter with value {i:04d}" for i in range(1, 1000)]
        e.put("run", self.tree().run | {"notes": notes, "completion_condition": "requested condition"})
        tools = self.tools("coordinator", False)
        feed = DecisionFeed()
        prompt = self.render(feed)
        self.assertIn("missing user directions 1–980", prompt)
        self.assertIn(notes[-1], prompt)
        self.assertNotIn(notes[-21], prompt)
        history, offset = [], 0
        while offset is not None:
            page = await self.tool(tools, "tree_read", view="directions", offset=offset)
            history.extend(row["message"] for row in page["items"])
            offset = page["next_offset"]
        self.assertEqual(history, notes)
        # A new request races with the review of the first 1,000.
        e.put("run", self.tree().run | {"notes": [*notes, "New priority"]})
        saved = await self.tool(tools, "directions_update", previous=0, through=1000, retire=list(range(2, 1000)),
                                reason="All earlier values replaced")
        self.assertEqual(saved["active"], [1, 1000])
        expected = [notes[0], notes[-1], "New priority"]
        for text in (self.render(feed), self.render(), str(e.agent_view("r", view="decision")),
                     str(e.agent_view("r")), str(e.state("r", detail=False)["run"])):
            for term in [*expected, "requested condition"]:
                self.assertIn(term, text)
            self.assertNotIn(notes[1], text)
            self.assertNotIn(notes[-2], text)
        self.assertEqual(e.agent_view("r", detail=True)["run"]["notes"], [*notes, "New priority"])
        for purpose in ("explore", "refine"):
            ctx = e.executor_context(self.tree().run, self.tree(), dict(parent=None, based_on=[], base="x"), purpose)
            self.assertEqual(ctx["user_directions"], expected)
        e.directions_update("r", 1000, 1001, [], "Restore older setting for control", [3])
        self.assertIn(notes[2], self.render())
        self.assertEqual(len(e.store.list("direction_review", "r")), 2)

    async def test_retirement_requires_an_explicit_valid_review(self):
        e = self.engine
        e.put("run", self.tree().run | {"notes": ["A", "B", "C"]})
        e.readers["reader"] = ("r", "worker")
        response = await self.post("reader", operation="directions_update", previous=0, through=3,
                                   retire=[1], reason="not allowed")
        self.assertEqual(response.status_code, 400)
        for args in [(1, 2, []), (0, 4, []), (0, 2, [3]), (0, 3, [1, 1]), (0, 3, [0])]:
            with self.assertRaises(ValueError):
                e.directions_update("r", *args, "invalid")
        self.assertEqual(e.directions_update("r", 0, 2, [2], "B withdrawn")["active"], [1])
        with self.assertRaises(ValueError):
            e.directions_update("r", 0, 3, [1], "stale")
        self.assertEqual(e.agent_view("r", view="decision")["run"]["notes"], ["A", "C"])

    async def test_only_compact_once_at_a_safe_boundary(self):
        e = self.engine
        gate = Compaction(e.store, "r", e.notify)
        session = SimpleNamespace(context_window=AsyncMock(return_value=ContextWindow(75, 100)),
                                  compact=AsyncMock(return_value=NativeResult(context_compacted=True)))
        self.assertFalse(await gate.before_wait(session, []))
        self.trial("still working")
        self.trial("result", status="failed", error="must review")
        self.assertFalse(await gate.before_wait(session, []))
        e.review_attempt("r", "result", "bad config", "retry")
        approval = dict(id="ask", run_id="r", status="pending")
        e.put("approval", approval)
        self.assertFalse(await gate.before_wait(session, []))
        e.put("approval", approval | {"status": "answered"})
        self.assertFalse(await gate.before_wait(session, ["stale"]))
        session.context_window.assert_not_awaited()
        session.context_window.return_value = None
        self.assertFalse(await gate.before_wait(session, []))
        session.context_window.return_value = ContextWindow(74, 100)
        self.assertFalse(await gate.before_wait(session, []))
        session.context_window.return_value = ContextWindow(75, 100)
        self.assertTrue(await gate.before_wait(session, []))
        self.assertFalse(await gate.before_wait(session, []))
        session.compact.assert_awaited_once()
        session.context_window.return_value = ContextWindow(30, 100)
        await gate.before_wait(session, [])
        session.context_window.return_value = ContextWindow(80, 100)
        session.compact.side_effect = RuntimeError("unsupported")
        self.assertTrue(await gate.before_wait(session, []))  # uncertain history, rebuild
        self.assertFalse(await gate.before_wait(session, []))
        self.assertEqual(e.lookup("run", "r")["status"], "running")

    async def test_steer_during_window_query_defers_compaction(self):
        e = self.engine
        self.trial("active")

        async def query():
            e.put("run", self.tree().run | {"notes": ["new direction"]})
            return ContextWindow(90, 100)

        gate = Compaction(e.store, "r", e.notify)
        session = SimpleNamespace(context_window=query, compact=AsyncMock())
        self.assertFalse(await gate.before_wait(session, []))
        self.assertFalse(await gate.before_wait(session, ["new direction"]))
        session.compact.assert_not_awaited()

    async def test_idle_coordinator_wakes_for_steering_while_worker_is_still_running(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        e.put("run", self.tree().run | {"evaluation": None})
        prompts = []
        working = []

        async def run(prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                self.trial("active")
                e.workers["active"] = asyncio.create_task(asyncio.Event().wait())
                return NativeResult()
            working.append(not e.workers["active"].done())
            return NativeResult(stop_reason="interrupted")

        @asynccontextmanager
        async def opener(options, events):
            yield SimpleNamespace(id="main", run=run)

        e.opener = opener
        with patch("eevee.research.engine.cli", return_value="fake"):
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                tasks.create_task(e.coordinate("r"))
                while "r" not in e.waiting:
                    await asyncio.sleep(0.001)
                await e.steer(self.tree().run, "Change the next comparison")
        self.assertEqual(working, [True])
        self.assertIn("Change the next comparison", prompts[-1])
        self.assertFalse(e.waiting)

    async def test_results_and_user_input_during_compact_survive_in_the_next_decision(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        e.put("run", self.tree().run | {"evaluation": None, "notes": ["outdated", "important"]})
        e.directions_update("r", 0, 2, [1], "withdrawn")
        self.trial("before", status="completed", delivered="report")
        e.review_attempt("r", "before", "known issue", "possible confounding", "ablate it")
        prompts = []

        async def run(prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                self.trial("during")
                e.workers["during"] = asyncio.create_task(asyncio.Event().wait())
                return NativeResult()
            return NativeResult(stop_reason="interrupted")

        async def compact():
            self.trial("during", status="completed", report="just arrived")
            e.put("run", self.tree().run | {"notes": ["outdated", "important", "updated focus"]})
            return NativeResult(context_compacted=True, usage=Usage(5, 1))

        @asynccontextmanager
        async def opener(options, events):
            yield SimpleNamespace(id="main", run=run, compact=compact,
                                  context_window=AsyncMock(return_value=ContextWindow(90, 100)))

        e.opener = opener
        with patch("eevee.research.engine.cli", return_value="fake"):
            await asyncio.wait_for(e.coordinate("r"), timeout=5)
        self.assertEqual(len(prompts), 2)
        for term in ("Strategy snapshot", "important", "updated focus", "just arrived", "possible confounding",
                     "ablate it", "処理時間を概算できる"):
            self.assertIn(term, prompts[1])
        self.assertNotIn("outdated", prompts[1])
        self.assertEqual(study_usage(e.store, "r")["coordinator"]["input_tokens"], 5)
        self.assertEqual(self.tree().unreviewed(), ["during"])

    async def test_codex_waits_for_the_manual_compaction_turn(self):
        queue = asyncio.Queue()
        rpc = SimpleNamespace(call=AsyncMock(return_value={"turn": {"id": "initial"}}), notifications=queue)
        session = CodexSession(rpc, "thread", None, SessionEvents(AsyncMock(), str, str))
        payload = {"threadId": "thread", "turnId": "initial"}
        queue.put_nowait(("thread/tokenUsage/updated", payload | {"tokenUsage": {
            "total": {"inputTokens": 90000, "outputTokens": 2000},
            "last": {"totalTokens": 450}, "modelContextWindow": 1000}}))
        queue.put_nowait(("turn/completed", payload | {"turn": {"id": "initial", "status": "completed"}}))
        await session.run("go")
        self.assertEqual(await session.context_window(), ContextWindow(450, 1000))
        rpc.call.return_value = {}
        task = asyncio.create_task(session.compact())
        await asyncio.sleep(0)
        rpc.call.assert_awaited_with("thread/compact/start", {"threadId": "thread"})
        queue.put_nowait(("turn/started", {"threadId": "thread", "turn": {"id": "manual"}}))
        queue.put_nowait(("item/completed", {"threadId": "thread", "turnId": "manual",
                                             "item": {"type": "contextCompaction"}}))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        with self.assertRaises(RuntimeError):
            await session.steer("later")
        queue.put_nowait(("turn/completed", {"threadId": "thread", "turn": {"id": "manual", "status": "completed"}}))
        self.assertTrue((await asyncio.wait_for(task, 1)).context_compacted)

    async def test_claude_requires_boundary_and_accounts_for_compaction(self):
        try:
            from claude_agent_sdk import ResultMessage
        except ImportError:
            self.skipTest("Requires the claude extra")
        prompts = []
        async def query(stream):
            prompts.extend([row["message"]["content"] async for row in stream])

        async def receive():
            if len(prompts) == 1:
                yield SimpleNamespace(subtype="compact_boundary")
            yield ResultMessage("success", 1, 1, False, 1, "claude", usage={"input_tokens": 5},
                                user_message_uuids=[])

        client = SimpleNamespace(query=query, receive_messages=receive,
                                 get_context_usage=AsyncMock(return_value={"totalTokens": 80, "maxTokens": 100}))
        session = MeteredSession(self.engine.store, "r", "coordinator", None, "claude")
        session.bind(ClaudeSession(client, "claude", None, SessionEvents(AsyncMock(), str, str)))
        self.assertEqual(await session.context_window(), ContextWindow(80, 100))
        self.assertTrue((await session.compact()).context_compacted)
        self.assertFalse((await session.compact()).context_compacted)
        self.assertEqual(prompts, ["/compact", "/compact"])
        self.assertEqual(study_usage(self.engine.store, "r")["coordinator"]["input_tokens"], 10)
