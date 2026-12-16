import asyncio
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from eevee.agents.session import Interaction, NativeResult

from eevee.evaluation.development import parse_observation
from eevee.evaluation.sandbox import CommandResult
from eevee.run_bridge import ApprovalResponse, Evaluation, coordinator_server, operator_server
from eevee.research.engine import RunEngine
from eevee.agents.permissions import interface_permissions
from eevee.research.prompts import PROMPT_VERSION
from eevee.research.selection import HypothesisEstimate
from eevee.run_service import Service
from eevee.research.store import RunStore
from eevee.research.tree import recovery_status


class RunServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_diagnosis_repair_and_discriminating_alternative_through_mcp(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / "project"
            project.mkdir()
            (project / "candidate.txt").write_text("baseline")
            (project / "eval.py").write_text("fixed evaluator")
            ids, prompts = {}, []
            timeouts = 0

            async def capture(_argv, *, cwd, **_kwargs):
                nonlocal timeouts
                candidate = (cwd / "candidate.txt").read_text()
                if candidate != "baseline":
                    attempt_id = cwd.name.removeprefix("evaluate-")
                    stored = engine.lookup("attempt", attempt_id)
                    self.assertEqual(stored["status"], "running")
                    self.assertTrue(stored["artifact"])
                    self.assertNotIn("observation", stored)
                if candidate == "validation" and not timeouts:
                    timeouts += 1
                    raise TimeoutError()
                result = {
                    "baseline": {"score": 10, "metrics": {"new_users_error": 18}},
                    "regressed": {"score": 12, "checks": {"weighting_active": {"status": "passed",
                                                                              "evidence": "The subgroup is weighted."}}},
                    "validation": {"score": 8},
                }[candidate]
                return CommandResult(0, (json.dumps(result) + "\n").encode(), b"")

            @asynccontextmanager
            async def opener(options, _events):
                if "hypothesis_run" not in options.allowed_tools:
                    async def run(prompt):
                        context, task = prompt.split("\n\n## Eevee assignment\n", 1)
                        context = json.loads(context.split("\n", 1)[1])
                        self.assertEqual(options.model, "coordinator-model")
                        candidate = Path(options.cwd) / "candidate.txt"
                        self.assertEqual(context["evaluation"]["command"], "python eval.py")
                        self.assertEqual(context["baseline"]["metrics"], {"new_users_error": 18})
                        self.assertEqual(context["prompt_version"], PROMPT_VERSION)
                        if task == "Implement weighting":
                            self.assertEqual(context["hypothesis"]["implementation_check"], "Inspect subgroup weights.")
                            self.assertEqual(candidate.read_text(), "baseline")
                            candidate.write_text("broken")
                            raise RuntimeError("Unknown weighting column")
                        if task == "Repair weighting":
                            self.assertEqual(candidate.read_text(), "broken")
                            self.assertEqual(context["starting_attempt_id"], ids["broken"])
                            self.assertEqual(context["evidence"][0]["failure"]["stage"], "executor")
                            candidate.write_text("regressed")
                        if task == "Check chronological validation":
                            self.assertEqual(candidate.read_text(), "baseline")
                            self.assertEqual(context["evidence"][0]["attempt_id"], ids["regressed"])
                            self.assertEqual(context["evidence"][0]["comparisons"]["baseline"]["effect"], "worse")
                            self.assertEqual(context["best_at_dispatch"]["score"], 10)
                            self.assertEqual(context["screening_plan"], "Compare two windows on the same rows.")
                            candidate.write_text("validation")
                            return NativeResult(text=json.dumps({"outcome": "The short window is promising.",
                                                                 "screening_results": "Short 8, long 9 on a small sample."}))
                        if task == "Retry evaluation":
                            self.assertEqual(candidate.read_text(), "validation")
                            self.assertEqual(context["evidence"][0]["evaluation_failure"], "timeout")
                        return NativeResult(text="Recorded which checks ran.")

                    yield SimpleNamespace(id=Path(options.cwd).name, run=run)
                    return

                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=Service(engine).app()),
                                             base_url="http://eevee") as client:
                    async def send(endpoint, **values):
                        response = await client.post(endpoint, json=values, headers={
                            "Authorization": f"Bearer {options.mcp_stdio[-1]}"})
                        self.assertEqual(response.status_code, 200, response.text)
                        return response.json()

                    server = coordinator_server(SimpleNamespace(call=send))

                    async def tool(name, *args, **kwargs):
                        return await server._tool_manager.get_tool(name).fn(*args, **kwargs)

                    async def dispatch(node, reason, goal, **details):
                        attempt = await tool("hypothesis_run", node, reason, goal=goal, **details)
                        await engine.workers[attempt["id"]]
                        return attempt["id"]

                    async def run(prompt):
                        prompts.append(prompt)
                        state = await tool("tree_read")
                        root_hypothesis = state["hypotheses"][0]
                        observation_id = root_hypothesis["baseline_observation"]["id"]
                        if len(prompts) == 1:
                            self.assertIn("Start by diagnosing the baseline", prompt)
                            self.assertIn('"new_users_error": 18', prompt)
                            a = await tool("hypothesis_propose", "Weight new users", "High group error", "Reduce error",
                                           mechanism="loss weighting", failure_pattern="new users",
                                           prediction="Lower held-out error", implementation_check="Inspect subgroup weights.",
                                           baseline_observation_id=observation_id)
                            b = await tool("hypothesis_propose", "Check temporal drift", "Examine shifts", "Measure holdout",
                                           mechanism="chronological validation")
                            ids.update(a=a["id"], b=b["id"])
                            estimates = [HypothesisEstimate(hypothesis_id=ids["a"], impact="high", confidence="high",
                                                            basis="The baseline has high new-user error."),
                                         HypothesisEstimate(hypothesis_id=ids["b"], impact="medium", confidence="low",
                                                            basis="No period breakdown yet.")]
                            compared = await tool("hypothesis_compare", [ids["a"], ids["b"]], estimates=estimates)
                            self.assertEqual(compared["priority"]["preferred"], [ids["a"]])
                            self.assertEqual(compared["priority"]["stronger_alternatives"], {ids["b"]: [ids["a"]]})
                            self.assertEqual([row["mechanism"] for row in compared["hypotheses"]],
                                             ["loss weighting", "chronological validation"])
                            self.assertEqual(compared["baseline"]["id"], observation_id)
                            ids["broken"] = await dispatch(ids["a"], "Address the subgroup error.", "Implement weighting",
                                                           compared_with=[ids["b"]])
                        elif len(prompts) == 2:
                            self.assertIn("Unknown weighting column", prompt)
                            await tool("review_attempt", ids["broken"], "The weighting code did not run.",
                                       "The missing column can explain the failure.", "Repair and verify the column.")
                            ids["regressed"] = await dispatch(ids["a"], "Isolate the implementation error.",
                                                              "Repair weighting", from_attempt_id=ids["broken"],
                                                              based_on=[ids["broken"]], purpose="repair")
                        elif len(prompts) == 3:
                            self.assertIn('"implementation_status": "passed"', prompt)
                            self.assertIn('"effect": "worse"', prompt)
                            await tool("review_attempt", ids["regressed"], "Weights ran; error rose.",
                                       "The development period may exaggerate the effect.", "Check chronological drift.")
                            ids["timeout"] = await dispatch(ids["b"], "Check drift after weighting worsened the score.",
                                                            "Check chronological validation", based_on=[ids["regressed"]],
                                                            screening_plan="Compare two windows on the same rows.")
                        elif len(prompts) == 4:
                            self.assertIn('"evaluation_failure": "timeout"', prompt)
                            self.assertIn("Short 8, long 9 on a small sample.", prompt)
                            self.assertIn('"evaluation_status": "not_assessed"', prompt)
                            await tool("review_attempt", ids["timeout"], "No valid score was produced.",
                                       "Evaluation may have stalled on I/O.", "Inspect evaluator timing and retry.")
                            ids["reassessed"] = await dispatch(ids["b"], "Retry the timed-out evaluator.",
                                                               "Retry evaluation", from_attempt_id=ids["timeout"],
                                                               based_on=[ids["timeout"]], purpose="reassess")
                        else:
                            await tool("review_attempt", ids["reassessed"], "Chronological check completed.",
                                       "The result may depend on this period.", "Compare another period if requested.")
                            await tool("finish_research", "Measured both directions under the requested checks.",
                                       True, "scope_complete", [ids["regressed"], ids["reassessed"]])
                        return NativeResult(text="Coordinator turn finished.")

                    yield SimpleNamespace(id="coordinator", model="coordinator-model", run=run)

            with (patch("eevee.research.engine.cli", return_value="fake"),
                  patch("eevee.research.engine.shutil.which", return_value="fake"),
                  patch("eevee.evaluation.development.capture", capture)):
                engine = RunEngine(project, root, root / "study.sock", opener)
                try:
                    condition = "Compare both mechanisms once validated."
                    run = engine.start("codex", "chat", "start", "Compare mechanisms on fixture data.", None,
                                       {"mode": "number", "command": "python eval.py", "direction": "minimize",
                                        "split": "dev", "protected_paths": ["eval.py"]},
                                       user_request=condition, completion_condition=condition)
                    await asyncio.wait_for(asyncio.shield(engine.tasks[run["id"]]), 5)
                    state = engine.state(run["id"])
                    self.assertEqual(state["run"]["status"], "completed", state["run"].get("error"))
                    broken, regressed, timeout, reassessed = state["attempts"]
                    self.assertEqual(broken["recovery"], "saved_artifact_available")
                    self.assertIn("missing column", broken["review"]["doubt"])
                    self.assertEqual(regressed["hypothesis_id"], broken["hypothesis_id"])
                    self.assertEqual(regressed["observation"]["score"], 12)
                    self.assertEqual(regressed["observation"]["comparisons"]["baseline"]["improvement"], -2)
                    self.assertIn("chronological drift", regressed["review"]["next_action"])
                    self.assertEqual(timeout["observation"]["failure_kind"], "timeout")
                    self.assertIn("Short 8", timeout["report_sections"]["screening_results"])
                    self.assertEqual(reassessed["artifact"], timeout["artifact"])
                    self.assertFalse(reassessed["candidate_changed"])
                    self.assertEqual(reassessed["observation"]["comparisons"]["baseline"]["improvement"], 2)
                    self.assertIn('"implementation_status": "not_assessed"', prompts[-1])
                    self.assertEqual((project / "candidate.txt").read_text(), "baseline")
                finally:
                    await engine.close()

    async def test_reviews_and_deferred_hypotheses_remain_available_after_service_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / "project"
            project.mkdir()
            (project / "score.txt").write_text("1")
            prompts, ids, measurements = [], {}, []

            @asynccontextmanager
            async def opener(options, _events):
                if "hypothesis_run" not in options.allowed_tools:
                    async def run(goal):
                        score = Path(options.cwd) / "score.txt"
                        before, after = goal.split("\n\n## Eevee assignment\n", 1)[1].split("->")
                        self.assertEqual(score.read_text(), before)
                        score.write_text(after)
                        return NativeResult(text=f"Observed improvement from {before} to {after}.")

                    yield SimpleNamespace(id=Path(options.cwd).name, run=run)
                    return

                async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=Service(engine).app()), base_url="http://eevee",
                        headers={"Authorization": f"Bearer {options.mcp_stdio[-1]}"}) as client:
                    async def send(endpoint, **values):
                        response = await client.post(endpoint, json=values)
                        if response.is_error:
                            raise ValueError(response.json()["error"])
                        return response.json()

                    server = coordinator_server(SimpleNamespace(call=send))

                    async def tool(name, *args, **kwargs):
                        return await server._tool_manager.get_tool(name).fn(*args, **kwargs)

                    async def dispatch(hypothesis, reason, goal, **details):
                        attempt = await tool("hypothesis_run", hypothesis, reason, goal=goal, **details)
                        await engine.workers[attempt["id"]]
                        return attempt

                    async def run(prompt):
                        prompts.append(prompt)
                        state = await tool("tree_read")
                        root_id = state["root_id"]
                        if len(prompts) == 1:
                            ids["a"] = (await tool("hypothesis_propose", "Improve A", "Direct signal", "Score A"))["id"]
                            ids["b"] = (await tool("hypothesis_propose", "Improve B", "Separate signal", "Score B"))["id"]
                            ids["b_child"] = (await tool("hypothesis_propose", "Refine B", "More flexible", "Score B+",
                                                         parent_id=ids["b"]))["id"]
                        elif len(prompts) == 2:
                            comparison = await tool("hypothesis_compare", [ids["a"], ids["b"]])
                            self.assertEqual([node["status"] for node in comparison["hypotheses"]], ["pending", "pending"])
                            self.assertFalse(state["attempts"])
                            first = await dispatch(ids["a"], "A isolates the expected signal.", "1->2",
                                                   compared_with=[ids["b"]])
                            ids["first"] = first["id"]
                        elif len(prompts) == 3:
                            await tool("review_attempt", ids["first"], "A improved the fixture.",
                                       "One condition cannot establish the mechanism.", "Test a refinement.")
                            ids["a_child"] = (await tool("hypothesis_propose", "Refine A", "First observation supports A",
                                                        "Score A+", parent_id=ids["a"], based_on=[ids["first"]]))["id"]
                            await tool("hypothesis_branch", ids["b"], "defer", "Run B once A isolates the signal.",
                                       evidence=[ids["first"]])
                            self.assertIn(ids["b_child"], [row["id"] for row in
                                          (await tool("hypothesis_compare"))["hypotheses"]])
                            child = await dispatch(ids["a_child"], "Verify the refinement on A.", "2->3")
                            self.assertEqual(child["parent"], ids["first"])
                            self.assertEqual(child["based_on"], [ids["first"]])
                            ids["child"] = child["id"]
                        elif len(prompts) == 4:
                            rows = {node["id"]: node for node in state["hypotheses"]}
                            self.assertEqual(rows[ids["a"]]["knowledge"]["best"]["attempt_id"], ids["child"])
                            self.assertEqual(rows[root_id]["knowledge"]["observed_count"], 2)
                            await tool("review_attempt", ids["child"], "The refinement improved A.",
                                       "Both changes were measured on one fixture.", "Compare the distinct B mechanism.")
                            await tool("hypothesis_summarize", ids["a"], "Refining A strengthened the signal.",
                                       [ids["first"], ids["child"]])
                            await tool("hypothesis_summarize", root_id, "A refinement reached the first target.",
                                       [ids["child"]])
                            await tool("finish_research", "First target verified.", True, "goal_met", [ids["child"]])
                        elif len(prompts) == 5:
                            self.assertEqual(options.resume_id, "coordinator")
                            self.assertIn("A refinement reached the first target.", prompt)
                            self.assertIn("Refining A strengthened the signal.", prompt)
                            self.assertIn("Run B once A isolates the signal.", prompt)
                            self.assertIn("Both changes were measured on one fixture.", prompt)
                            rows = {node["id"]: node for node in state["hypotheses"]}
                            self.assertEqual(rows[ids["b_child"]]["status"], "pending")
                            self.assertEqual(rows[ids["b"]]["deferred"]["action"], "defer")
                            descendant = (await tool("hypothesis_propose", "Check B further", "Disambiguate A's result",
                                                     "Score new detail", parent_id=ids["b_child"],
                                                     based_on=[ids["child"]]))["id"]
                            followup = await dispatch(descendant, "Compare the other mechanism on the same candidate.",
                                                      "3->4", from_attempt_id=ids["child"])
                            self.assertEqual(followup["parent"], ids["child"])
                            ids["followup"] = followup["id"]
                        else:
                            rows = {node["id"]: node for node in state["hypotheses"]}
                            self.assertTrue(rows[root_id]["knowledge"]["synthesis"]["has_new_observations"])
                            await tool("review_attempt", ids["followup"], "B improved the combined candidate.",
                                       "The effect may require A.", "Ablate A to test the interaction.")
                            await tool("finish_research", "Further observation verified.", True, "goal_met", [ids["followup"]])
                        return NativeResult(text="Coordinator turn completed.")

                    yield SimpleNamespace(id="coordinator", run=run)

            async def measure(run, digest, name):
                measurements.append(name)
                return {"outcome": "measured", "score": int(engine.artifacts.text(
                    engine.artifacts.manifest(digest)["score.txt"])[0])}

            with patch("eevee.research.engine.cli", return_value="fake"):
                engine = RunEngine(project, root, root / "unused.sock", opener)
                engine.measure = measure
                try:
                    condition = "Verify a gain from A or B and summarize."
                    run = engine.start("codex", "chat", "start", "Verify A or B.", None,
                                       {"mode": "number", "direction": "maximize"}, user_request=condition,
                                       completion_condition=condition)
                    await asyncio.wait_for(asyncio.shield(engine.tasks[run["id"]]), 5)
                    self.assertEqual(engine.state(run["id"])["run"]["status"], "completed")
                finally:
                    await engine.close()

                engine = RunEngine(project, root, root / "unused.sock", opener)
                engine.measure = measure
                try:
                    await engine.control(run["id"], "resume")
                    await asyncio.wait_for(asyncio.shield(engine.tasks[run["id"]]), 5)
                    state = engine.state(run["id"])
                    self.assertEqual(state["run"]["status"], "completed")
                    self.assertEqual(state["attempts"][0]["compared_with"], [ids["b"]])
                    self.assertEqual((project / "score.txt").read_text(), "1")
                    branch = engine.state(run["id"], ids["a"])
                    self.assertEqual(len(branch["attempts"]), 2)
                    self.assertEqual(branch["hypotheses"][0]["knowledge"]["best"]["score"], 3)
                    self.assertEqual(state["hypotheses"][0]["knowledge"]["best"]["score"], 4)
                    self.assertEqual(measurements, ["baseline", ids["first"], ids["child"], ids["followup"]])
                    self.assertEqual(engine.state(run["id"], ids["b_child"])["hypotheses"][0]["status"], "pending")
                    reopened = engine.edit_branch(run["id"], ids["b"], "reopen", "Compare under the new criterion.")
                    self.assertEqual([item["action"] for item in reopened["branch_history"]], ["defer", "reopen"])
                    self.assertEqual(engine.state(run["id"], ids["b_child"])["hypotheses"][0]["status"], "pending")
                finally:
                    await engine.close()

    async def test_observation_drives_another_decision_without_forcing_a_fixed_attempt_count(self):
        for bounded in (False, True):
            with self.subTest(bounded=bounded), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                project = root / "project"
                project.mkdir()
                (project / "score.txt").write_text("1")
                prompts, delegated = [], []
                reviewed_second = asyncio.Event()

                @asynccontextmanager
                async def opener(options, _events):
                    async def run(prompt):
                        if "hypothesis_run" not in options.allowed_tools:
                            if "Investigate overlooked directions" in prompt:
                                return NativeResult(text='{"outcome":"Inspecting score.txt suggests an alternate condition."}')
                            (Path(options.cwd) / "score.txt").write_text(prompt.split("\n\n## Eevee assignment\n", 1)[1])
                            return NativeResult(text="Fixture candidate written.")
                        prompts.append(prompt)
                        run_id = next(iter(engine.tasks))
                        if len(prompts) == 1:
                            first = engine.delegate(run_id, "2" if bounded else "0", None, "Test the initial idea.")
                            delegated.append(first["id"])
                            await engine.workers[first["id"]]
                            if bounded:
                                with self.assertRaisesRegex(ValueError, "review_attempt"):
                                    engine.propose_conclusion(run_id, "Finished the one test.", True,
                                                              "scope_complete", delegated)
                                engine.review_attempt(run_id, first["id"], "The score improved.",
                                                      "The change may be fixture-specific.", "Retest with another fixture.")
                            result = engine.propose_conclusion(run_id, "Initial experiment is done.", bounded,
                                                               "scope_complete" if bounded else "diminishing_returns",
                                                               delegated)
                            self.assertEqual(result["status"], "proposed" if bounded else "checkpoint")
                        elif not bounded and len(prompts) == 2:
                            self.assertIn(f"Attempt {delegated[0]}", prompt)
                            self.assertIn("independent score: 0", prompt)
                            self.assertIn("Latest checkpoint", prompt)
                            engine.review_attempt(run_id, delegated[0], "The first candidate regressed.",
                                                  "The condition may favor the baseline.", "Test an alternate condition.")
                            result = engine.propose_conclusion(run_id, "The initial idea has been assessed.", True,
                                                               "goal_met", delegated)
                            self.assertEqual(result["status"], "checkpoint")
                            engine.delegate(run_id, "Investigate overlooked directions", None,
                                            "Check alternate conditions", purpose="explore", deliverable="report")
                        elif not bounded and len(prompts) == 3:
                            scout = engine.state(run_id)["attempts"][1]
                            self.assertEqual(scout["context"]["purpose"], "explore")
                            self.assertNotIn("observation", scout)
                            self.assertIn("Inspecting score.txt", prompt)
                            engine.review_attempt(run_id, scout["id"], "An alternate condition is available.",
                                                  "The source fixture does not establish its effect.", "Measure it.")
                            second = engine.delegate(run_id, "3", None, "Measure the suggested alternate condition.",
                                                     based_on=[delegated[0], scout["id"]])
                            delegated.append(second["id"])
                        elif bounded:
                            self.assertIn("You may retain it", prompt)
                            return NativeResult(text="The single requested experiment is complete.")
                        else:
                            self.assertIn(f"Attempt {delegated[-1]}", prompt)
                            engine.review_attempt(run_id, delegated[-1], "The alternate condition improved the result.",
                                                  "It could be sensitive to the fixture.", "Check on a different split.")
                            reviewed_second.set()
                            await asyncio.Future()
                        return NativeResult(text="Coordinator turn finished.")

                    yield SimpleNamespace(id=Path(options.cwd).name, run=run)

                async def measure(run, digest, name):
                    entry = engine.artifacts.manifest(digest)["score.txt"]
                    return {"outcome": "measured", "score": int(engine.artifacts.text(entry)[0])}

                with patch("eevee.research.engine.cli", return_value="fake"):
                    engine = RunEngine(project, root, root / "unused.sock", opener)
                    engine.measure = measure
                    try:
                        request = "Try one experiment." if bounded else "Keep exploring ways to improve the score."
                        if not bounded:
                            with self.assertRaisesRegex(ValueError, "Quote the user's explicit completion condition"):
                                engine.start("codex", "chat", "start", "Try the first idea and stop.", None,
                                             {"mode": "number"}, user_request=request, completion_condition="Stop at 3.")
                        launched = engine.start("codex", "chat", "start", "Try the first idea and stop.", None,
                                                {"mode": "number"}, user_request=request,
                                                completion_condition=request if bounded else None)
                        if bounded:
                            await asyncio.wait_for(asyncio.shield(engine.tasks[launched["id"]]), 3)
                        else:
                            await asyncio.wait_for(reviewed_second.wait(), 3)
                            self.assertEqual(engine.lookup("run", launched["id"])["status"], "running")
                            await engine.control(launched["id"], "pause")
                        state = engine.state(launched["id"])
                        self.assertIn(request, prompts[0])
                        if bounded:
                            self.assertEqual(state["run"]["status"], "completed")
                            self.assertEqual(state["run"]["conclusion"]["evidence"], [delegated[-1]])
                            self.assertEqual(state["run"]["conclusion"]["reason"], "scope_complete")
                            self.assertEqual(len(state["attempts"]), 1)
                        else:
                            self.assertEqual(state["run"]["status"], "paused")
                            self.assertNotIn("conclusion", state["run"])
                            self.assertEqual(state["run"]["checkpoint"]["reason"], "goal_met")
                            first, scout, second = state["attempts"]
                            self.assertEqual(second["based_on"], [first["id"], scout["id"]])
                            self.assertEqual(second["review"]["next_action"], "Check on a different split.")
                            self.assertEqual(len(engine.store.list("attempt_review", launched["id"])), 3)
                    finally:
                        await engine.close()

    async def test_study_finishes_with_named_observations_and_no_aggregate_score(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / "project"
            project.mkdir()
            (project / "importer.txt").write_text("original")
            revisions = []
            responses = {
                "original": {"metrics": {"duplicates": 30}, "summary": "Reimport creates duplicate rows."},
                "changed": {"metrics": {"duplicates": 0, "elapsed_ms": 182},
                            "checks": {"reimport": {"status": "passed", "evidence": "Row count held steady."},
                                       "crash_recovery": {"status": "not_assessed"}},
                            "summary": "Reimport is idempotent on the recording."},
            }

            async def capture(_argv, *, cwd, **_kwargs):
                payload = responses[(cwd / "importer.txt").read_text()]
                return CommandResult(0, json.dumps(payload).encode(), b"")

            @asynccontextmanager
            async def opener(options, events):
                async def run(prompt):
                    if "hypothesis_run" not in options.allowed_tools:
                        self.assertIn("natural Japanese", options.system)
                        events.activity({"kind": "tool_result", "name": "commandExecution", "text": "duplicate rows: 0"})
                        (Path(options.cwd) / "importer.txt").write_text("changed")
                        report = {"outcome": "再取込で重複しなかった。", "work": "同じファイルを2回取り込んだ。",
                                  "limitations": "異常終了後の復旧は未確認。"}
                        return NativeResult(text=json.dumps(report, ensure_ascii=False))
                    run_id = next(iter(engine.tasks))
                    if not revisions:
                        self.assertIn("Reimport creates duplicate rows.", prompt)
                        hypothesis = engine.propose_hypothesis(run_id, "Make import idempotent", "Check duplicate rows.",
                                                               "Reimport the same file", details={
                                                                   "title": "再取込の重複防止",
                                                                   "assumptions": "注文IDが入力元で一意",
                                                               })
                        candidate = engine.run_hypothesis(run_id, hypothesis["id"], "Check duplicate rows.",
                                                          title="同一ファイルの再取込")
                        revisions.append(candidate["id"])
                        await engine.workers[candidate["id"]]
                    else:
                        self.assertIn("Reimport is idempotent on the recording.", prompt)
                        self.assertIn("異常終了後の復旧は未確認。", prompt)
                        self.assertNotIn("independent score:", prompt)
                        engine.review_attempt(run_id, revisions[0], "The recorded data reimports without duplicates.",
                                              "Crash recovery has not been exercised.", "Test an interrupted import.")
                        engine.propose_conclusion(run_id, "Verified the requested reimport behavior.", True,
                                                  "scope_complete", revisions, candidate_attempt_id=revisions[0])
                    return NativeResult(text="Coordinator turn finished.")

                yield SimpleNamespace(id=Path(options.cwd).name, run=run)

            config = Evaluation(command="uv run python evaluate.py", mode="observations").model_dump(exclude_none=True)
            with (patch("eevee.research.engine.cli", return_value="fake"),
                  patch("eevee.research.engine.shutil.which", return_value="codex"),
                  patch("eevee.evaluation.development.capture", side_effect=capture)):
                engine = RunEngine(project, root, root / "unused.sock", opener)
                try:
                    condition = "Verify that reimporting this recording creates no duplicates."
                    launched = engine.start("codex", "chat", "start", "Investigate reimport behavior", None, config,
                                            user_request=condition, completion_condition=condition, language="ja")
                    await asyncio.wait_for(engine.tasks[launched["id"]], 3)
                    state = engine.state(launched["id"])
                    self.assertEqual(state["run"]["status"], "completed")
                    self.assertEqual(state["run"]["conclusion"]["selection"]["attempt_id"], revisions[0])
                    self.assertEqual(state["run"]["baseline_observation"]["metrics"], {"duplicates": 30})
                    self.assertIsNone(state["hypotheses"][0]["knowledge"]["best"])
                    self.assertEqual(state["hypotheses"][1]["status"], "tested")
                    self.assertEqual(state["hypotheses"][1]["title"], "再取込の重複防止")
                    self.assertEqual(state["hypotheses"][1]["assumptions"], "注文IDが入力元で一意")
                    self.assertEqual(state["attempts"][0]["title"], "同一ファイルの再取込")
                    self.assertIn("duplicate rows: 0", engine.store.db.execute(
                        "SELECT body FROM attempt_activity WHERE attempt_id=?", (revisions[0],)).fetchone()[0])
                    observation, = engine.search_evidence(launched["id"], outcome="observed")["observations"]
                    self.assertIsNone(observation["score"])
                    self.assertEqual(observation["checks"]["crash_recovery"]["status"], "not_assessed")
                    self.assertEqual(observation["metrics"], {"duplicates": 0, "elapsed_ms": 182})
                finally:
                    await engine.close()
            self.assertEqual(parse_observation(b'{"metrics": {"latency": 50}}', "number", "x", "x").failure_kind,
                             "invalid_output")
            self.assertEqual(parse_observation(b'{"score": 5}', "observations", "x", "x").failure_kind,
                             "invalid_output")

    async def test_pause_preserves_edits_from_an_interrupted_executor_without_scoring(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / "project"
            project.mkdir()
            (project / "candidate.txt").write_text("seed")
            candidate_written = asyncio.Event()

            @asynccontextmanager
            async def opener(options, _events):
                async def run(_prompt):
                    if "hypothesis_run" in options.allowed_tools:
                        run_id = next(iter(engine.tasks))
                        engine.delegate(run_id, "Edit the candidate", None, "Test whether the change helps.")
                    else:
                        (Path(options.cwd) / "candidate.txt").write_text("partial candidate")
                        candidate_written.set()
                    await asyncio.Future()

                async def interrupt():
                    return None

                yield SimpleNamespace(id=Path(options.cwd).name, run=run, interrupt=interrupt)

            with patch("eevee.research.engine.cli", return_value="fake"):
                engine = RunEngine(project, root, root / "study.sock", opener)
                try:
                    run = engine.start("codex", "chat", "start", "Investigate the candidate.", None, None)
                    await asyncio.wait_for(candidate_written.wait(), 3)
                    await engine.control(run["id"], "pause")
                    state = engine.state(run["id"])
                    self.assertEqual(state["run"]["status"], "paused")
                    attempt, = state["attempts"]
                    self.assertEqual(attempt["status"], "interrupted")
                    self.assertEqual(attempt["recovery"], "saved_artifact_available")
                    self.assertNotIn("observation", attempt)
                    entry = engine.artifacts.manifest(attempt["artifact"])["candidate.txt"]
                    self.assertEqual(engine.artifacts.text(entry), ["partial candidate"])
                finally:
                    await engine.close()

    async def test_study_can_reuse_only_an_explicit_grant_for_the_same_permission(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            engine = RunEngine(workspace, workspace, workspace / "unused.sock")
            self.addAsyncCleanup(engine.close)
            run = {"id": "run", "run_id": "run", "status": "running"}
            engine.put("run", run)
            engine.put("run", run | {"id": "unrelated", "run_id": "unrelated"})
            operation = "item/permissions/requestApproval"
            request = Interaction("Codex", operation, {"permissions": {"network": {"enabled": True}}}, ("approve",))
            coordinator = asyncio.create_task(engine.request("run", "coordinator", "coordinator", request, workspace))
            executor = asyncio.create_task(engine.request("run", "executor", "executor", request, workspace / "attempt"))
            await asyncio.sleep(0)
            first, second = engine.state("run")["approvals"]
            engine.answer("run", first["id"], "approve", None)
            self.assertEqual((await coordinator).action, "approve")
            self.assertFalse(executor.done())
            engine.answer("run", second["id"], "approve", None, remember=True)
            self.assertEqual((await executor).action, "approve")

            self.assertEqual((await engine.request("run", "new", "executor", request, workspace / "new")).action,
                             "approve")
            self.assertEqual(engine.store.list("approval", "run")[-1]["reused_from"], second["id"])

            changed = Interaction("Codex", operation, {"permissions": {"fileSystem": {"write": [str(workspace)]}}},
                                  ("approve", "decline"))
            waits = [asyncio.create_task(engine.request("run", "new", "executor", changed, workspace)),
                     asyncio.create_task(engine.request("unrelated", "new", "executor", request, workspace))]
            await asyncio.sleep(0)
            try:
                self.assertEqual(len(engine.state("run")["approvals"]), 1)
                self.assertEqual(len(engine.state("unrelated")["approvals"]), 1)
                self.assertTrue(all(not task.done() for task in waits))
            finally:
                for task in waits:
                    task.cancel()
                await asyncio.gather(*waits, return_exceptions=True)

    def test_claude_mode_is_read_from_the_interface_hook(self):
        self.assertEqual(interface_permissions("claude", {"permission_mode": "acceptEdits"}, Path.cwd()),
                         {"mode": "acceptEdits"})
        self.assertEqual(interface_permissions("claude", {"permission_mode": "auto"}, Path.cwd()), {"mode": "auto"})
        self.assertEqual(interface_permissions("claude", {"permission_mode": "unknown"}, Path.cwd()), {})

    def test_recovery_expires_live_approvals_and_keeps_completed_work(self):
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "runs.sqlite3"
            stored = RunStore(database)
            stored.create({"id": "run", "run_id": "run", "status": "running"}, "codex", "chat", "command")
            stored.put("attempt", {"id": "saved", "run_id": "run", "status": "completed", "artifact": "candidate"})
            stored.put("attempt", {"id": "live", "run_id": "run", "status": "running", "artifact": "before-eval"},
                       "attempt.artifact_saved")
            stored.put("attempt", {"id": "queued", "run_id": "run", "status": "queued"})
            stored.put("approval", {"id": "prompt", "run_id": "run", "status": "pending"})
            stored.db.close()
            recovered = RunStore(database)
            try:
                recovered.recover()
                self.assertEqual(recovered.current("codex", "chat"), "run")
                self.assertEqual(recovered.get("run", "run")["status"], "interrupted")
                live = recovered.get("attempt", "live")
                self.assertEqual(live["status"], "unknown")
                self.assertEqual(live["artifact"], "before-eval")
                self.assertEqual(recovery_status(live), "saved_artifact_available")
                self.assertEqual(recovery_status(recovered.get("attempt", "queued")), "no_saved_candidate")
                self.assertEqual(recovered.get("attempt", "saved")["artifact"], "candidate")
                self.assertEqual(recovered.get("approval", "prompt")["status"], "expired")
            finally:
                recovered.db.close()

    async def test_native_binding_approval_and_resume_after_detaching(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            directory = project / ".eevee/service"
            directory.mkdir(parents=True)
            (project / "seed.txt").write_text("work in progress")
            transcript = directory / "native.jsonl"
            turn = {"type": "turn_context", "payload": {"cwd": str(project), "approval_policy": "on-request",
                    "approvals_reviewer": "user", "sandbox_policy": {"type": "workspace-write"}}}
            message = {"type": "response_item", "payload": {"type": "message", "role": "user",
                       "content": [{"type": "input_text", "text": "Explore improvements in this fixture."}]}}
            transcript.write_text(json.dumps(message) + "\n" + json.dumps(turn) + "\n")
            gate = asyncio.Event()
            seen = []

            @asynccontextmanager
            async def open_session(options, events):
                if "hypothesis_run" not in options.allowed_tools:
                    self.assertEqual(options.permissions["sandbox"], "read-only")
                    self.assertEqual(options.model, "resumed-model")

                    async def investigate(_prompt):
                        return NativeResult(text="The fixture is ready for another investigation.")

                    yield SimpleNamespace(id="discovery", run=investigate)
                    return
                seen.append(options.resume_id)
                self.assertEqual(options.model, "resumed-model" if options.resume_id else None)
                self.assertEqual(options.permissions["sandbox"], "read-only" if options.resume_id else "workspace-write")
                self.assertEqual(options.permissions["approval"], "on-request")
                self.assertEqual(options.permissions["reviewer"], "user")

                async def run(_prompt):
                    if options.resume_id is None:
                        decision = await events.request(Interaction("test native client", "read fixture", {}, ("approve", "decline")))
                        seen.append(decision.action)
                        await gate.wait()
                    return NativeResult(text="Finished this part of the study.")

                async def interrupt():
                    gate.set()

                self.assertEqual((Path(options.cwd) / "seed.txt").read_text(), "work in progress")
                yield SimpleNamespace(id="native-coordinator", run=run, interrupt=interrupt)

            with patch("eevee.research.engine.cli", return_value="fake"):
                engine = RunEngine(project, directory, directory / "unused.sock", open_session)
                self.addAsyncCleanup(engine.close)
                app = Service(engine).app()
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://eevee") as client:
                    async def bind(session, model=None):
                        channel = (await client.post("/v1/channels", json={"provider": "codex", "model": model})).json()["channel"]
                        headers = {"Authorization": f"Bearer {channel}"}
                        response = await client.post("/v1/bind", headers=headers, json={
                            "session_id": session, "cwd": str(project), "transcript_path": str(transcript),
                        })
                        self.assertEqual(response.status_code, 200, response.text)
                        return headers, response.json()["context_ref"]

                    async def call(binding, operation, **values):
                        return await client.post("/v1/interface", headers=binding[0],
                                                 json={"context_ref": binding[1], "operation": operation, **values})

                    first = await bind("actual-chat-id")
                    start = {"command_id": "first-start", "goal": "Measure the fixture"}
                    launched = (await call(first, "start", **start)).json()
                    self.assertEqual(launched["user_request"], "Explore improvements in this fixture.")
                    retry = (await call(first, "start", **start)).json()
                    self.assertEqual(launched["id"], retry["id"])
                    for _ in range(200):
                        state = (await call(first, "status")).json()
                        if state["approvals"]:
                            break
                        await asyncio.sleep(0.01)
                    approval = state["approvals"][0]
                    wrong = await bind("different-chat-id")
                    self.assertEqual((await call((wrong[0], first[1]), "status")).status_code, 400)
                    self.assertEqual((await call(wrong, "answer", request_id=approval["id"], action="approve")).status_code, 400)
                    resumed = await bind("actual-chat-id", model="resumed-model")
                    self.assertEqual((await call(resumed, "status")).json()["run"]["id"], launched["id"])
                    async def bridge(_endpoint, **body):
                        return (await call(resumed, body.pop("operation"), **{
                            key: value for key, value in body.items() if key != "context_ref"
                        })).json()

                    connection = SimpleNamespace(call=bridge)
                    server = operator_server(connection)
                    review = server._tool_manager.get_tool("research_review").fn
                    for elicit in (AsyncMock(return_value=SimpleNamespace(action="cancel")),
                                   AsyncMock(side_effect=TimeoutError)):
                        unanswered = await review(resumed[1], approval["id"], SimpleNamespace(elicit=elicit))
                        self.assertEqual(unanswered["status"], "pending")
                        self.assertEqual((await call(resumed, "status")).json()["approvals"], [approval])
                        self.assertEqual(seen, [None])
                    ctx = SimpleNamespace(elicit=AsyncMock(return_value=SimpleNamespace(action="accept", data=ApprovalResponse(confirm=True))))
                    answer = await review(resumed[1], approval["id"], ctx)
                    self.assertEqual(answer, {"status": "approve"})
                    self.assertIn("read fixture", ctx.elicit.call_args.args[0])
                    await asyncio.sleep(0)
                    self.assertEqual(seen, [None, "approve"])
                    self.assertEqual((await call(resumed, "control", action="pause")).json()["status"], "paused")
                    condition = "Stop after checking the fixture once."
                    with transcript.open("a") as stream:
                        stream.write(json.dumps({"type": "response_item", "payload": {
                            "type": "message", "role": "user", "content": [{"type": "input_text", "text": condition}],
                        }}) + "\n")
                    self.assertEqual((await call(resumed, "steer", message=condition,
                                                 completion_condition=condition)).status_code, 200)
                    self.assertEqual((await call(resumed, "status")).json()["run"]["completion_condition"], condition)
                    self.assertEqual((await call(resumed, "steer", message="Continue exploring.",
                                                 completion_condition="")).status_code, 200)
                    self.assertIsNone((await call(resumed, "status")).json()["run"]["completion_condition"])
                    turn["payload"]["sandbox_policy"]["type"] = "read-only"
                    with transcript.open("a") as stream:
                        stream.write(json.dumps(turn) + "\n")
                    self.assertEqual((await call(resumed, "control", action="resume")).json()["status"], "queued")
                    await engine.tasks[launched["id"]]
                    self.assertEqual(seen[-1], "native-coordinator")
                    self.assertEqual((await call(resumed, "status")).json()["run"]["status"], "incomplete")
