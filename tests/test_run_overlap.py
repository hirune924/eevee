import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from eevee.agents.session import NativeResult

from eevee.research.engine import RunEngine
from eevee.research.stagnation import candidates
from eevee.research.tree import HypothesisTree


class RunOverlapTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self, directory, *, reuse):
        root = Path(directory)
        project = root / "project"
        project.mkdir()
        (project / "result.txt").write_text("baseline")

        @asynccontextmanager
        async def opener(options, _events):
            async def write_candidate(_prompt):
                (Path(options.cwd) / "result.txt").write_text("same candidate")
                return NativeResult(text="Saved the candidate.")
            yield SimpleNamespace(id=Path(options.cwd).name, run=write_candidate)

        engine = RunEngine(project, root, root / "run.sock", opener)
        baseline = engine.artifacts.save(project)
        evaluation = {"mode": "number", "direction": "maximize", "reuse_identical": reuse, "minimum_improvement": 1}
        run = {"id": "study", "run_id": "study", "status": "running", "provider": "codex", "model": None,
               "goal": "Improve", "notes": [], "baseline": baseline, "evaluation": evaluation,
               "evaluation_contract_id": "dev", "baseline_observation": {"id": "base", "score": 2, "contract_id": "dev"}}
        engine.store.create(run, "codex", "chat", "test")
        return engine, run, opener

    def propose(self, engine, label, test, *, family=None, parent=None):
        return engine.propose_hypothesis("study", label, "Evaluate the change", test, parent,
                                         details={"mechanism_family": family})["id"]

    async def wait(self, engine, *attempts):
        await asyncio.wait_for(asyncio.gather(*(engine.workers[item["id"]] for item in attempts)), 4)
        return [engine.lookup("attempt", item["id"]) for item in attempts]

    async def test_concurrent_reuse_retains_provenance_and_verification(self):
        with tempfile.TemporaryDirectory() as directory, patch("eevee.research.engine.cli", return_value="fake"):
            engine, run, opener = self.fixture(directory, reuse=True)
            calls = []
            entered = asyncio.Event()
            release = asyncio.Event()

            async def measure(_run, _artifact, key):
                calls.append(key)
                entered.set()
                await release.wait()
                return {"id": "obs-" + key, "contract_id": "dev", "outcome": "measured", "score": 2.5}

            try:
                engine.measure = measure
                first = self.propose(engine, "Calendar adjustment", "Check demand error", family="calendar")
                second = self.propose(engine, "Another calendar adjustment", "Check demand error", parent=first)
                other = self.propose(engine, "Weather mechanism", "Check weather calibration", family="weather")
                hints = engine.compare_hypotheses("study")["overlap_hints"]
                self.assertEqual(hints[first][0]["hypothesis_id"], second)
                self.assertEqual(hints[first][0]["relation"], "same_check")
                self.assertNotIn(other, hints)
                one = engine.run_hypothesis("study", first, "Check the candidate.")
                await asyncio.wait_for(entered.wait(), 3)
                two = engine.run_hypothesis("study", second, "Check the same measure.")

                async def second_is_ready():
                    while not engine.lookup("attempt", two["id"]).get("artifact"):
                        await engine.changed.wait()

                await asyncio.wait_for(second_is_ready(), 3)
                self.assertEqual(calls, [one["id"]])
                release.set()
                one, two = await self.wait(engine, one, two)
                self.assertEqual(calls, [one["id"]])
                self.assertEqual(two["observation"]["reused_from"],
                                 {"attempt_id": one["id"], "observation_id": one["observation"]["id"]})
                self.assertEqual(two["observation"]["id"], "obs-" + two["id"])
                self.assertEqual(two["artifact"], one["artifact"])
                state = engine.state("study")
                self.assertEqual(state["exploration"]["reused_evaluations"], 1)
                self.assertEqual(state["exploration"]["primary_artifacts_per_family"], {"calendar": 1})
                self.assertEqual(candidates(HypothesisTree(engine.store, run)), [])

                replay = engine.reproduce("study", one["id"], "Measure noise with a deliberate repeat.")
                replay, = await self.wait(engine, replay)
                self.assertEqual(calls[-1], replay["id"])
                self.assertNotIn("reused_from", replay["observation"])
                independent = engine.run_hypothesis("study", other, "Use a different test question.")
                independent, = await self.wait(engine, independent)
                self.assertEqual(independent["artifact"], one["artifact"])
                self.assertEqual(calls[-1], independent["id"])
                self.assertNotIn("reused_from", independent["observation"])
                engine.put("run", run | {"status": "paused"})
            finally:
                await engine.close()

            engine = RunEngine(engine.project, engine.directory, engine.socket, opener)
            try:
                engine.measure = measure
                engine.put("run", run)
                third = self.propose(engine, "The same calendar check after restart", "Check demand error", parent=first)
                after_restart, = await self.wait(engine, engine.run_hypothesis("study", third, "Resume the comparison."))
                self.assertEqual(after_restart["observation"]["reused_from"]["attempt_id"], one["id"])
                self.assertEqual(len(calls), 3)
            finally:
                await engine.close()

    async def test_failed_measurement_is_retried_and_reuse_can_be_disabled(self):
        for reuse in (True, False):
            with self.subTest(reuse=reuse), tempfile.TemporaryDirectory() as directory, \
                    patch("eevee.research.engine.cli", return_value="fake"):
                engine, _, _ = self.fixture(directory, reuse=reuse)
                calls = []

                async def measure(_run, _artifact, key):
                    calls.append(key)
                    return {"id": "obs-" + key, "contract_id": "dev", "outcome": "execution_error",
                            "failure_kind": "timeout", "score": None} if len(calls) == 1 else {
                            "id": "obs-" + key, "contract_id": "dev", "outcome": "measured", "score": 2}

                try:
                    engine.measure = measure
                    nodes = [self.propose(engine, f"Calendar {i}", "Same question") for i in range(3)]
                    records = []
                    for node in nodes:
                        item, = await self.wait(engine, engine.run_hypothesis("study", node, "Compare the result."))
                        records.append(item)
                    self.assertNotIn("evaluation_duplicate", records[1])
                    self.assertEqual(records[2]["evaluation_duplicate"]["source_attempt_id"], records[1]["id"])
                    self.assertEqual(records[2]["evaluation_duplicate"]["status"],
                                     "reused" if reuse else "measured_again")
                    self.assertEqual(len(calls), 2 if reuse else 3)
                finally:
                    await engine.close()
