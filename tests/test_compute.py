import asyncio
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_experiment_plans as fixtures
from eevee.agents.session import NativeResult
from eevee.research.compute import ComputePool


class ComputeTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.SharedExperiments.setUp
    tools = fixtures.SharedExperiments.tools
    tool = fixtures.SharedExperiments.tool
    post = fixtures.SharedExperiments.post

    async def test_fifo_retries_and_cancelled_waiters(self):
        pool = ComputePool(2)
        self.assertTrue(await pool.acquire("a"))
        self.assertTrue(await pool.acquire("b"))
        for key in ("c", "d", "c"):
            self.assertFalse(await pool.acquire(key, timeout=0))
        self.assertEqual(pool.state()["waiting"], ["c", "d"])
        pool.release("b")
        self.assertTrue(await pool.acquire("c"))
        self.assertEqual(pool.state()["holding"], ["a", "c"])
        pool.release("d")
        pool.release("d")
        self.assertEqual(pool.state()["waiting"], [])
        with self.assertRaises(ValueError):
            ComputePool(True)

    async def test_mixed_providers_share_compute_with_evaluation_and_light_work_can_start(self):
        engine = self.engine
        run = engine.lookup("run", "r") | {"compute_slots": 1, "permissions": {"reviewer": "auto_review"},
                                          "secondary": {"provider": "claude", "ratio": 0.5}}
        engine.put("run", run)
        running, reading, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
        order = []

        @asynccontextmanager
        async def opener(options, _events):
            key = Path(options.cwd).name
            task = engine.lookup("attempt", key)["goal"]

            async def respond(_):
                order.append(task)
                if task == "first":
                    running.set()
                    await finish.wait()
                elif task == "read":
                    self.assertIn("without a slot", options.system)
                    reading.set()
                else:
                    self.assertEqual(options.permissions, {"mode": "auto"})
                    self.assertIn("with a slot", options.system)
                return NativeResult(text='{"submitted":"candidate"}' if task == "read" else '{"submitted":"report"}')
            yield SimpleNamespace(id=key, run=respond)

        async def measure(_run, _digest, key):
            self.assertEqual(engine.agent_view("r", view="live")["compute"]["holding"], [key])
            order.append("score")
            return {"score": 3, "outcome": "measured"}

        engine.opener, engine.measure = opener, measure
        coordinator = self.tools("coordinator", False)
        with patch("eevee.research.engine.cli", side_effect=lambda provider: provider):
            first = await self.tool(coordinator, "delegate", goal="first", reason="train")
            await asyncio.wait_for(running.wait(), 4)
            second = await self.tool(coordinator, "delegate", goal="second", reason="batch", workload="compute")
            third = await self.tool(coordinator, "delegate", goal="read", reason="review", workload="light")
            tasks = list(engine.workers.values())
            await asyncio.wait_for(reading.wait(), 4)
            async with asyncio.timeout(4):
                while len(engine.compute_pool(run).state()["waiting"]) < 2:
                    await asyncio.sleep(0.01)
            self.assertEqual([first["provider"], second["provider"]], ["codex", "claude"])
            self.assertEqual(engine.state("r")["compute"]["waiting"], [second["id"], third["id"]])
            self.assertEqual(engine.lookup("attempt", second["id"])["status"], "queued")
            self.assertEqual(order, ["first", "read"])
            finish.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
        self.assertEqual(order, ["first", "read", "second", "score"])
        self.assertEqual(engine.compute_pool(run).state(), {"slots": 1, "holding": [], "waiting": []})
        for record in engine.state("r")["attempts"]:
            self.assertEqual(record["status"], "completed", record.get("error"))

    async def test_executor_can_only_manage_own_slot_and_failure_frees_it(self):
        engine = self.engine
        run = engine.lookup("run", "r") | {"compute_slots": 1}
        engine.put("run", run)
        seen = []

        @asynccontextmanager
        async def opener(options, _events):
            key = Path(options.cwd).name
            token = options.mcp_stdio[-1]
            reader = self.tools(token, True)

            async def respond(_):
                for operation in ("status", "acquire", "release", "acquire"):
                    state = await self.tool(reader, "compute_slot", action=operation)
                    seen.append(state["granted"])
                self.assertEqual(state["holding"], [key])
                raise RuntimeError("interrupted calculation")
            yield SimpleNamespace(id=key, run=respond)

        engine.opener = opener
        with patch("eevee.research.engine.cli", return_value="fake"):
            job = engine.delegate("r", "inspect", reason="read", workload="light")
            await asyncio.wait_for(engine.workers[job["id"]], 4)
        self.assertEqual(seen, [False, True, False, True])
        self.assertIn("interrupted calculation", engine.lookup("attempt", job["id"])["error"])
        self.assertFalse(engine.compute_pool(run).state()["holding"])
        self.assertEqual((await self.post("coordinator", operation="compute_slot", action="release")).status_code, 400)

    async def test_pause_preserves_unsent_work_and_resume_can_change_capacity(self):
        engine = self.engine
        run = engine.lookup("run", "r") | {"compute_slots": 1, "secondary": {"provider": "claude", "ratio": 0.2}}
        engine.put("run", run)
        await engine.compute_pool(run).acquire("busy")
        job = engine.delegate("r", "test", reason="compare")
        await asyncio.sleep(0)
        self.assertEqual(engine.compute_pool(run).state()["waiting"], [job["id"]])
        engine.tasks["r"] = asyncio.create_task(asyncio.sleep(60))
        await engine.control("r", "pause")
        self.assertTrue(engine.lookup("attempt", job["id"])["dispatch_pending"])
        self.assertEqual(engine.lookup("attempt", job["id"])["status"], "queued")
        self.assertFalse(engine.compute_pool(run).state()["waiting"])
        engine.coordinate = AsyncMock()
        await engine.control("r", "resume", compute_slots=2, secondary_mode="default")
        await engine.tasks.pop("r")
        resumed = engine.lookup("run", "r")
        self.assertEqual(resumed["secondary"]["permission_mode"], "default")
        self.assertEqual(engine.compute_pool(resumed).slots, 2)

    async def test_cancel_retires_queued_work_even_before_first_event_loop_turn(self):
        engine = self.engine
        run = engine.lookup("run", "r") | {"compute_slots": 1}
        engine.put("run", run)
        await engine.compute_pool(run).acquire("busy")
        engine.tasks["r"] = asyncio.create_task(asyncio.sleep(60))
        first = engine.delegate("r", "one", reason="first")
        await asyncio.sleep(0)
        second = engine.delegate("r", "two", reason="second")
        await engine.control("r", "cancel")
        for item in (first, second):
            row = engine.lookup("attempt", item["id"])
            self.assertEqual(row["status"], "interrupted")
            self.assertFalse(row["dispatch_pending"])
        self.assertFalse(engine.compute_pool(run).state()["waiting"])

    async def test_baseline_and_failed_evaluation_do_not_leak_slots(self):
        engine = self.engine
        run = engine.lookup("run", "r") | {"compute_slots": 1}
        engine.put("run", run)
        pool = engine.compute_pool(run)
        engine.measure = AsyncMock(side_effect=RuntimeError("failed to start"))
        await pool.acquire("busy")
        baseline = asyncio.create_task(engine.ensure_baseline(run))
        await asyncio.sleep(0)
        engine.measure.assert_not_awaited()
        self.assertEqual(pool.state()["waiting"], ["baseline"])
        pool.release("busy")
        with self.assertRaisesRegex(RuntimeError, "failed to start"):
            await asyncio.wait_for(baseline, 2)
        self.assertFalse(pool.state()["holding"])
        with self.assertRaisesRegex(RuntimeError, "failed to start"):
            await engine.evaluate_attempt(run, {"id": "trial", "artifact": "test"})
        self.assertFalse(pool.state()["holding"])
