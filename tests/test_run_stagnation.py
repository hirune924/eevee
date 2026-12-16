import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from eevee.agents.session import NativeResult

from eevee.research.engine import RunEngine


class StagnationTests(unittest.IsolatedAsyncioTestCase):
    def add_study(self, engine):
        run = {"id": "run", "run_id": "run", "status": "running", "goal": "improve the predictor",
               "provider": "codex", "model": None, "notes": [], "baseline": "baseline",
               "evaluation": {"mode": "number", "direction": "minimize", "minimum_improvement": 5},
               "evaluation_contract_id": "contract",
               "baseline_observation": {"id": "baseline-observation", "contract_id": "contract", "score": 100}}
        engine.store.create(run, "codex", "chat", "start")
        return run

    def propose(self, engine, label, parent=None, family=None):
        return engine.propose_hypothesis("run", label, "Why", "Test", parent,
                                         details={"mechanism_family": family})["id"]

    def queue(self, engine, attempt_id, hypothesis_id):
        engine.put("attempt", {"id": attempt_id, "run_id": "run", "hypothesis_id": hypothesis_id,
                               "status": "queued", "base": "baseline", "goal": "Measure"})

    def resolve(self, engine, attempt_id, score, *, artifact=None, contract="contract", failure_kind=None):
        observation = {"id": "obs-" + attempt_id, "contract_id": contract, "score": score}
        if failure_kind:
            observation["failure_kind"] = failure_kind
        if score is not None and score > 100:
            observation["comparisons"] = {"baseline": {"effect": "worse"}}
        attempt = engine.lookup("attempt", attempt_id)
        engine.put("attempt", attempt | {"status": "completed", "artifact": artifact or attempt_id,
                                        "observation": observation}, "attempt.completed")
        return engine.record_stagnation(engine.lookup("run", "run"))

    async def test_progress_tracks_the_incumbent_and_resolved_attempts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = RunEngine(root, root, root / "s.sock")
            self.addAsyncCleanup(engine.close)
            run = self.add_study(engine)
            branch = self.propose(engine, "Calendar adjustment")
            for key in ("late", "early", "timeout", "other", "unchanged", "tie", "repeat", "active"):
                self.queue(engine, key, branch)
            self.resolve(engine, "early", 96)
            self.resolve(engine, "timeout", None, failure_kind="timeout")
            self.resolve(engine, "other", 1, contract="other-split")
            self.resolve(engine, "unchanged", 50, artifact="baseline")
            self.resolve(engine, "tie", 96)
            self.resolve(engine, "late", 90)
            self.resolve(engine, "repeat", 40, artifact="late")
            comparison = engine.compare_hypotheses("run", [branch])
            progress = comparison["progress"]
            self.assertEqual(progress["improved_at"], [1, 6])
            self.assertEqual(progress["best"]["attempt_id"], "late")
            self.assertEqual(progress["attempts_since_improvement"], 1)
            self.assertEqual(progress["resolved_attempts"], 7)
            self.assertEqual([item["attempt_id"] for item in comparison["in_flight"]], ["active"])
            engine.put("run", run | {"evaluation": {"mode": "observations"}})
            self.assertIsNone(engine.compare_hypotheses("run")["progress"])

    async def test_tradeoffs_and_unestimated_ideas_stay_visible_on_reassessment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = RunEngine(root, root, root / "s.sock")
            self.addAsyncCleanup(engine.close)
            self.add_study(engine)
            a, b, c, d = [self.propose(engine, title) for title in ("Large change", "Small change", "Tuning", "New")]
            estimates = [
                {"hypothesis_id": a, "impact": "high", "confidence": "medium", "cost": "high", "basis": "Large slice"},
                {"hypothesis_id": b, "impact": "medium", "confidence": "high", "cost": "low", "basis": "Repair"},
                {"hypothesis_id": c, "impact": "medium", "confidence": "high", "cost": "high", "basis": "Tuning"},
            ]
            priority = engine.compare_hypotheses("run", estimates=estimates)["priority"]
            # Even if an older client supplies costs, they cannot break a tie.
            self.assertEqual(priority["preferred"], [a, b, c])
            self.assertEqual(priority["stronger_alternatives"], {})
            self.assertTrue(all("cost" not in estimate for estimate in priority["estimates"]))
            self.assertEqual(priority["unassessed"], [d])
            estimates[2].update(impact="high", basis="New evidence with cached features")
            self.assertEqual(engine.compare_hypotheses("run", estimates=estimates)["priority"]["preferred"], [c])
            with self.assertRaisesRegex(ValueError, "hypothesis ID"):
                engine.compare_hypotheses("run", [a], estimates=estimates)
            self.assertEqual(len(engine.compare_hypotheses("run")["hypotheses"]), 4)

    async def test_stagnation_uses_distinct_comparable_candidates_in_completion_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = RunEngine(root, root, root / "s.sock")
            try:
                run = self.add_study(engine)
                branch = self.propose(engine, "Calendar adjustment", family="calendar")
                first = self.propose(engine, "Smaller shift", branch)
                second = self.propose(engine, "Larger shift", branch)
                other = self.propose(engine, "Independent weather model", family="weather")
                legacy = engine.lookup("hypothesis", other) | {"expected_cost": "high"}
                engine.put("hypothesis", legacy)
                self.queue(engine, "first-enqueued", first)
                self.queue(engine, "second-enqueued", second)
                self.assertEqual(self.resolve(engine, "second-enqueued", 102), [])
                engine.summarize_hypothesis("run", branch, "One candidate worsened.", ["second-enqueued"])
                for attempt_id, score, hints in (
                    ("timeout", None, {"failure_kind": "timeout"}),
                    ("different-split", 101, {"contract": "other-split"}),
                    ("same-code", 102, {"artifact": "second-enqueued"}),
                ):
                    self.queue(engine, attempt_id, first)
                    self.assertEqual(self.resolve(engine, attempt_id, score, **hints), [])
                notice, = self.resolve(engine, "first-enqueued", 98)
                self.assertEqual([e["attempt_id"] for e in notice["evidence"]],
                                 ["second-enqueued", "first-enqueued"])
                self.assertEqual([e["improvement"] for e in notice["evidence"]], [-2, 2])
                self.assertEqual(notice["alternatives"][0]["hypothesis_id"], other)
                self.assertNotIn("expected_cost", notice["alternatives"][0])
                self.assertNotIn("expected_cost", engine.compare_hypotheses("run", [other])["hypotheses"][0])
                self.assertEqual(engine.lookup("hypothesis", other)["expected_cost"], "high")
                knowledge = engine.state("run", branch)["hypotheses"][0]["knowledge"]
                self.assertEqual(knowledge["outcomes"], {"measured": 4, "observed": 0, "unassessed": 1, "failed": 0})
                self.assertTrue(knowledge["synthesis"]["has_new_observations"])
                self.assertEqual(knowledge["recent_findings"][-1]["attempt_id"], "first-enqueued")
                engine.summarize_hypothesis("run", branch, "Offsets had little effect.", ["second-enqueued", "first-enqueued"],
                                            conditions="Comparable period", open_question="Weather?")
                engine.summarize_hypothesis("run", "run", "Try a different mechanism.", ["first-enqueued"])
                page = engine.search_evidence("run", branch, mechanism="calendar", outcome="regression", limit=1)
                self.assertEqual(page["observations"][0]["attempt_id"], "same-code")
                older = engine.search_evidence("run", branch, mechanism="calendar", outcome="regression",
                                               before=page["before"], limit=1)
                self.assertEqual(older["observations"][0]["attempt_id"], "different-split")
                self.assertEqual([v["summary"] for v in page["synthesis_history"]],
                                 ["One candidate worsened.", "Offsets had little effect."])
                self.assertEqual(engine.record_stagnation(run)[0]["id"], notice["id"])
                events = [e for e in engine.store.events("run", 0) if e["type"] == "research.stagnation"]
                self.assertEqual([e["data"]["id"] for e in events], [notice["id"]])
                self.propose(engine, "Another untested mechanism", family="trend")
                self.queue(engine, "switch", other)
                engine.put("attempt", engine.lookup("attempt", "switch") | {"based_on": ["first-enqueued"]})
                self.assertEqual(engine.state("run")["stagnation"], [])
                self.queue(engine, "improvement", first)
                self.assertEqual(self.resolve(engine, "improvement", 90), [])
                self.assertEqual(engine.state("run")["stagnation"], [])
            finally:
                await engine.close()

            engine = RunEngine(root, root, root / "s.sock")
            try:
                self.assertEqual(engine.record_stagnation(engine.lookup("run", "run")), [])
                self.assertEqual(len(engine.search_evidence("run")["stagnation_history"]), 1)
                state = engine.state("run")
                root_view = state["hypotheses"][0]
                self.assertEqual(root_view["knowledge"]["synthesis"]["evidence"], ["first-enqueued"])
                self.assertTrue(root_view["knowledge"]["synthesis"]["has_new_observations"])
            finally:
                await engine.close()

    async def test_missing_native_session_reuses_stagnation_and_subtree_synthesis(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            (project / "fixture.txt").write_text("ready")
            opens, prompts = [], []

            @asynccontextmanager
            async def opener(options, _events):
                opens.append(options.resume_id)
                if options.resume_id:
                    raise RuntimeError("No conversation found with session ID.")

                async def turn(prompt):
                    prompts.append(prompt)
                    for key in ("one", "two"):
                        engine.review_attempt("run", key, "Calendar regressed.", "Only one split was used.",
                                              "Try a distinct mechanism on the same split.")
                    engine.propose_conclusion("run", "Recorded result.", True, "scope_complete", ["one", "two"])
                    return NativeResult(text="Done.")

                yield SimpleNamespace(id="replacement", run=turn)

            engine = RunEngine(project, root, root / "s.sock", opener)
            run = self.add_study(engine)
            parent = self.propose(engine, "Calendar", family="calendar")
            child = self.propose(engine, "Refine calendar", parent)
            alternative = self.propose(engine, "Use weather", family="weather")
            self.queue(engine, "one", parent)
            self.queue(engine, "two", child)
            self.resolve(engine, "one", 101)
            notice, = self.resolve(engine, "two", 103)
            engine.summarize_hypothesis("run", parent, "Child also regressed.", ["two"], conditions="Fixed split.")
            engine.summarize_hypothesis("run", "run", "Weather remains open after calendar regression.", ["two"])
            snapshot = engine.artifacts.save(project)
            condition = "Report the observed impact of the calendar changes."
            engine.put("run", run | {"status": "paused", "baseline": snapshot, "session_id": "missing",
                                    "user_request": condition, "completion_condition": condition})
            await engine.close()

            engine = RunEngine(project, root, root / "s.sock", opener)
            with patch("eevee.research.engine.cli", return_value="fake"):
                try:
                    await engine.control("run", "resume")
                    await asyncio.wait_for(asyncio.shield(engine.tasks["run"]), 3)
                    self.assertEqual(opens, ["missing", None])
                    self.assertIn("Child also regressed.", prompts[0])
                    self.assertIn("Weather remains open after calendar regression.", prompts[0])
                    self.assertIn("Stagnation evidence for reconsideration", prompts[0])
                    self.assertIn(alternative, prompts[0])
                    self.assertEqual(engine.lookup("run", "run")["status"], "completed")
                    events = engine.store.events("run", 0)
                    self.assertEqual([e["data"]["id"] for e in events if e["type"] == "research.stagnation"],
                                     [notice["id"]])
                    self.assertEqual(len([e for e in events if e["type"] == "session.restored_from_study"]), 1)
                finally:
                    await engine.close()
