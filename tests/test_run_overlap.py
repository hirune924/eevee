import asyncio
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from eevee.agents.session import NativeResult

from eevee.research.engine import RunEngine
from eevee.research.prompts import coordinator_prompt, executor_report
from eevee.research.stagnation import candidates
from eevee.research.tree import HypothesisTree


class ExecutorReportTests(unittest.TestCase):
    def test_plain_and_fenced_reports_without_a_submission(self):
        body = '{"screening_results":"A 2.5, B 2.1."}'
        for text in (body, f"```\n{body}\n```", f"```json\n{body}\n```"):
            with self.subTest(text=text):
                self.assertEqual(executor_report(text), json.loads(body))

    def test_uses_one_explicit_submission_without_borrowing_from_examples_or_logs(self):
        text = """Example:
```json
{"submitted":"candidate","proposals":["example"]}
```
調査結果
```JSON
{"submitted":"report","outcome":"改善なし"}
```
Logs:
```json
{"outcome":"measured","score":8}
```
```python
{"submitted":"candidate"}
```"""
        self.assertEqual(executor_report(text.replace("\n", "\r\n")),
                         {"submitted": "report", "outcome": "改善なし"})

    def test_does_not_interpret_inline_examples_or_invalid_blocks_as_submissions(self):
        for text in ('Example: `{"submitted":"candidate"}`', '```json\n{"submitted":"report"\n```',
                     '```json\n[{"submitted":"report"}]\n```', 'Log:\n```json\n{"score":7}\n```'):
            with self.subTest(text=text):
                self.assertEqual(executor_report(text), {})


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

    async def test_next_decision_receives_timing_and_cross_branch_comparison_without_steering(self):
        with tempfile.TemporaryDirectory() as directory, patch("eevee.research.engine.cli", return_value="fake"):
            engine, run, _ = self.fixture(directory, reuse=False)
            self.addAsyncCleanup(engine.close)

            @asynccontextmanager
            async def opener(options, _events):
                async def execute(prompt):
                    score = "4" if prompt.split("\n\n## Eevee assignment\n", 1)[1].startswith("Direct test") else "3"
                    (Path(options.cwd) / "result.txt").write_text(score)
                    return NativeResult(text='{"screening_results":"The proxy favored B."}' if score == "3" else "Done")
                yield SimpleNamespace(id=Path(options.cwd).name, run=execute)

            async def measure(_run, artifact, key):
                entry = engine.artifacts.manifest(artifact)["result.txt"]
                return {"id": "obs-" + key, "contract_id": "dev", "outcome": "measured",
                        "score": int(engine.artifacts.text(entry)[0])}

            engine.opener, engine.measure = opener, measure
            first = self.propose(engine, "Replace estimator", "Direct measurement")
            best, = await self.wait(engine, engine.run_hypothesis(
                "study", first, "Test a promising model", goal="Direct test"))
            other = self.propose(engine, "Alternate features", "Test with the baseline model")
            trial, = await self.wait(engine, engine.run_hypothesis(
                "study", other, "Test a different mechanism", goal="Try two feature sets",
                screening_plan="Select the best on a shared sample."))
            self.assertEqual(trial["context"]["user_directions"], [])
            evidence = engine.compare_hypotheses("study", [other])["related_attempts"][other][0]
            self.assertEqual(evidence["comparisons"]["baseline"]["effect"], "better")
            self.assertEqual(evidence["comparisons"]["best_at_dispatch"], {
                "score": 4, "observation_id": best["observation"]["id"], "effect": "worse", "improvement": -1})
            self.assertEqual(engine.search_evidence("study", outcome="regression")["observations"], [])
            self.assertGreaterEqual(evidence["executor_seconds"], 0)
            self.assertGreaterEqual(evidence["evaluation_seconds"], 0)
            prompt = coordinator_prompt(run, [trial], tree=HypothesisTree(engine.store, run), deciding=True)
            for field in ("best_at_dispatch", "executor_seconds", "evaluation_seconds", "The proxy favored B."):
                self.assertIn(field, prompt)

    async def test_executor_prose_followed_by_json_controls_evaluation_and_next_decision(self):
        with tempfile.TemporaryDirectory() as directory, patch("eevee.research.engine.cli", return_value="fake"):
            engine, run, _ = self.fixture(directory, reuse=False)
            self.addAsyncCleanup(engine.close)
            report = {"submitted": "report", "outcome": "6種類とも分割間のばらつきの範囲内",
                      "limitations": "単独の効果のみ", "next_check": "組み合わせを検証する",
                      "sources": ["分割別の正解数"], "proposals": ["交互作用を調べる", "別のモデルで再検証する"]}
            candidate = {"submitted": "candidate", "outcome": "誤りが減った", "proposals": ["反転した例を調べる"]}
            replies = [f"**結果**をまとめます。\n\n```json\n{json.dumps(s, ensure_ascii=False, indent=2)}\n```"
                       for s in (report, candidate)]
            responses = iter(replies)

            @asynccontextmanager
            async def opener(options, _events):
                async def execute(_prompt):
                    (Path(options.cwd) / "result.txt").write_text("changed")
                    return NativeResult(text=next(responses))
                yield SimpleNamespace(id=Path(options.cwd).name, run=execute)

            engine.opener = opener
            engine.measure = AsyncMock(return_value={"id": "obs", "contract_id": "dev",
                                                     "outcome": "measured", "score": 3})
            trials = []
            for sections, reply, requested in zip((report, candidate), replies, ("candidate", "auto")):
                order = engine.delegate("study", "Test the change", reason="Check the effect", deliverable=requested)
                trial, = await self.wait(engine, order)
                self.assertEqual(trial["report"], reply)
                self.assertEqual(trial["report_sections"], sections)
                self.assertEqual(trial["delivered"], sections["submitted"])
                trials.append(trial)
            investigation, submission = trials
            self.assertNotIn("observation", investigation)
            self.assertEqual(submission["observation"]["score"], 3)
            engine.measure.assert_awaited_once()
            prompt = coordinator_prompt(run, trials, tree=HypothesisTree(engine.store, run), deciding=True)
            for field in ("outcome", "limitations", "next_check"):
                self.assertIn(report[field], prompt)
            options = engine.compare_hypotheses("study")["options"]["items"]
            self.assertCountEqual([(p["attempt_id"], p["proposal"]) for p in options if p["kind"] == "proposal"],
                                  [(t["id"], p) for t in trials for p in t["report_sections"]["proposals"]])

    async def test_diagnostic_uses_report_and_screened_candidate_gets_independent_evaluation(self):
        with tempfile.TemporaryDirectory() as directory, patch("eevee.research.engine.cli", return_value="fake"):
            engine, _, _ = self.fixture(directory, reuse=False)
            measured = []

            @asynccontextmanager
            async def opener(options, _events):
                async def run(prompt):
                    if "Compare smoothing strengths" in prompt:
                        (Path(options.cwd) / "result.txt").write_text("selected by screening")
                        return NativeResult(text='{"screening_results":"A 2.5, B 2.1. Selected A."}')
                    if "Compare moving averages" in prompt:
                        return NativeResult(text='{"screening_results":"Both variants worse than control."}')
                    return NativeResult(text="The residuals are concentrated at weekends.")

                yield SimpleNamespace(id=Path(options.cwd).name, run=run)

            async def measure(_run, artifact, key):
                measured.append(key)
                self.assertEqual(engine.artifacts.text(engine.artifacts.manifest(artifact)["result.txt"])[0],
                                 "selected by screening")
                return {"id": "obs-" + key, "contract_id": "dev", "outcome": "measured", "score": 2.25}

            engine.opener = opener
            engine.measure = measure
            try:
                diagnostic = self.propose(engine, "Inspect residuals", "Group errors by weekday")
                report, = await self.wait(engine, engine.run_hypothesis(
                    "study", diagnostic, "Check the weekend effect", purpose="diagnostic"))
                self.assertNotIn("observation", report)
                self.assertEqual(engine.compare_hypotheses("study")["hypotheses"], [])
                average = self.propose(engine, "Moving averages", "Predict weekend residuals")
                rejected, = await self.wait(engine, engine.run_hypothesis(
                    "study", average, "Check simple windows first", purpose="experiment",
                    screening_plan="Compare moving averages and select only if better than the control."))
                self.assertNotIn("observation", rejected)
                self.assertNotIn("evaluation_seconds", rejected)
                self.assertFalse(rejected["candidate_changed"])
                self.assertEqual(engine.compare_hypotheses("study")["hypotheses"], [])
                node = self.propose(engine, "Smoothing", "Check weekend demand")
                trial, = await self.wait(engine, engine.run_hypothesis(
                    "study", node, "Use the largest residual slice", based_on=[report["id"]],
                    screening_plan="Compare smoothing strengths on the same sample and select the best."))
                self.assertEqual(measured, [trial["id"]])
                self.assertEqual(trial["observation"]["score"], 2.25)
                self.assertIn("A 2.5", trial["report_sections"]["screening_results"])
                self.assertEqual(engine.state("study")["exploration"]["progress"]["improved_at"], [3])
                replay, = await self.wait(engine, engine.reproduce("study", trial["id"], "Check run-to-run variance"))
                self.assertEqual(measured, [trial["id"], replay["id"]])
            finally:
                await engine.close()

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
                self.assertNotIn("evaluation_seconds", two)
                self.assertNotIn("best_at_dispatch", two["observation"]["comparisons"])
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
