import asyncio
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from eevee.agents.session import NativeResult
from eevee.evaluation.holdout import finalize_run
from eevee.evaluation.sandbox import CommandResult, SandboxError
from eevee.research.engine import RunEngine
from eevee.research.tree import measured_change
from eevee.run_service import Service


class RunFinalTests(unittest.IsolatedAsyncioTestCase):
    def setup_study(self, directory, *, finished=False, opener=None):
        root = Path(directory).resolve()
        project = root / "project"
        service = project / ".eevee" / "service"
        service.mkdir(parents=True)
        engine = RunEngine(project, service, root / "research.sock", opener)
        code = project / "prediction.txt"
        code.write_text("1")
        baseline = engine.artifacts.save(project)
        code.write_text("2")
        artifact = engine.artifacts.save(project)
        code.write_text("1")
        evaluation = {"command": "score development", "mode": "number", "split": "dev",
                      "direction": "maximize", "metric": "accuracy"}
        run = {"id": "study", "run_id": "study", "status": "completed" if finished else "running",
               "provider": "codex", "model": None, "goal": "Improve", "notes": [],
               "baseline": baseline, "evaluation": evaluation, "evaluation_contract_id": "dev-contract",
               "baseline_observation": {"id": "obs-baseline", "score": 0, "contract_id": "dev-contract"}}
        engine.store.create(run, "codex", "chat", "start")
        node = {"id": "parent", "run_id": "study", "parent_id": "study", "hypothesis": "Add feature",
                "rationale": "Test a feature", "test": "Independent score"}
        engine.put("hypothesis", node)
        candidate = {"id": "candidate", "run_id": "study", "hypothesis_id": "parent", "status": "completed",
                     "base": baseline, "artifact": artifact, "goal": "Try a feature",
                     "observation": {"id": "obs-candidate", "score": 1, "contract_id": "dev-contract"}}
        engine.put("attempt", candidate)
        return engine, candidate

    async def test_final_result_is_operator_only_and_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            engine, candidate = self.setup_study(directory)
            checks = []
            self.addAsyncCleanup(engine.close)
            root = Path(directory)
            (root / "grader.py").write_text("# The grader call is mocked in this test.\n")
            bundle = root / "private.json"
            contract = {"split": "reserved", "input": [0], "expected": [1],
                        "command": ["python", "predict.py"], "grader": "grader.py"}
            bundle.write_text(json.dumps(contract))
            runtime = {"runtime": "codex-seatbelt-v1", "codex_version": "test", "python_sha256": "executable"}

            class Runner:
                async def prepare(self):
                    return runtime

                async def predict_project(self, workspace, _command, data, *, timeout):
                    self.assertEqual(json.loads(data), [0])
                    value = int((workspace / "prediction.txt").read_text())
                    checks.append(value)
                    return json.dumps([value]).encode()

                assertEqual = self.assertEqual

            async def grade(_command, *, data, **_kwargs):
                values = json.loads(data)
                return CommandResult(0, str(int(values["expected"] == values["predictions"])).encode(), b"")

            app = Service(engine).app()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://eevee") as client:
                channel = (await client.post("/v1/channels", json={"provider": "codex"})).json()["channel"]
                headers = {"Authorization": f"Bearer {channel}"}
                binding = (await client.post("/v1/bind", headers=headers,
                            json={"session_id": "chat", "cwd": str(engine.project)})).json()["context_ref"]

                async def interface(operation, **payload):
                    return await client.post("/v1/interface", headers=headers,
                                             json={"operation": operation, "context_ref": binding, **payload})

                self.assertEqual((await interface("freeze", attempt_id="candidate")).status_code, 400)
                engine.propose_conclusion("study", "Verified on dev.", False, "progress", ["candidate"],
                                          candidate_attempt_id="candidate")
                run = engine.lookup("run", "study")
                engine.put("run", run | {"status": "paused"})
                frozen = (await interface("freeze")).json()
                self.assertEqual(frozen["status"], "frozen")
                self.assertEqual(frozen["candidate"], candidate["artifact"])
                self.assertEqual((await interface("freeze", attempt_id="other")).status_code, 400)
                self.assertEqual((await interface("control", action="resume")).status_code, 400)

                # Resume a holdout started before the shared demo launcher was removed.
                with patch("shutil.which", return_value=None), self.assertRaises(SandboxError):
                    await finalize_run(engine.project, engine.directory, "study", bundle)
                engine.put("final", frozen | {"status": "evaluating", "holdout_runtime": runtime | {
                    "launcher_sha256": "legacy-launcher", "limits": {"wall_seconds": 20},
                }})
                with patch("eevee.evaluation.holdout.NativeRunner", Runner), patch("eevee.evaluation.holdout.capture", grade):
                    report = await finalize_run(engine.project, engine.directory, "study", bundle)
                self.assertEqual(report["status"], "baseline_retained")
                self.assertEqual(report["holdout_runtime"], runtime)
                self.assertEqual(report["selected_artifact"], candidate["base"])
                self.assertEqual(checks, [1, 2])
                self.assertNotIn("expected", report["holdout_contract"])
                with patch("eevee.evaluation.holdout.NativeRunner", side_effect=AssertionError("unexpected measurement")):
                    self.assertEqual(await finalize_run(engine.project, engine.directory, "study", bundle), report)
                    bundle.write_text(json.dumps(contract | {"expected": [2]}))
                    with self.assertRaisesRegex(ValueError, "different holdout"):
                        await finalize_run(engine.project, engine.directory, "study", bundle)
                self.assertEqual((await interface("status")).json()["final_evaluation"], report)
                engine.agents["candidate-session"] = "study"
                agent = await client.post("/v1/agent", headers={"Authorization": "Bearer candidate-session"},
                                          json={"operation": "tree"})
                self.assertNotIn("final_evaluation", agent.json())
                self.assertNotIn("holdout_contract", agent.text)

    async def test_reproduction_and_ablation_record_matched_conditions(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []

            @asynccontextmanager
            async def opener(options, _events):
                async def edit(prompt):
                    self.assertIn('"kind": "ablation"', prompt)
                    self.assertEqual((Path(options.cwd) / "prediction.txt").read_text(), "2")
                    (Path(options.cwd) / "prediction.txt").write_text("1")
                    return NativeResult(text="Removed only the feature.")
                yield SimpleNamespace(id="worker", run=edit)

            engine, source = self.setup_study(directory, opener=opener)
            self.addAsyncCleanup(engine.close)

            async def measure(run, artifact, key):
                value = int(engine.artifacts.text(engine.artifacts.manifest(artifact)["prediction.txt"])[0])
                calls.append((run["evaluation"]["split"], artifact))
                return {"id": "obs-" + key, "score": value, "outcome": "measured",
                        "contract_id": run["evaluation_contract_id"]}

            engine.measure = measure
            replay = engine.reproduce("study", "candidate", "Check repeatability.")
            await engine.workers[replay["id"]]
            replay = engine.lookup("attempt", replay["id"])
            self.assertEqual(replay["artifact"], source["artifact"])
            self.assertEqual(calls, [("dev", source["artifact"])])
            self.assertEqual(replay["observation"]["comparisons"]["starting_attempt"]["observation_id"], "obs-candidate")
            self.assertFalse(measured_change(replay))
            node = engine.propose_hypothesis("study", "Remove feature", "Isolate effect", "Compare on another period",
                                             parent_id="parent")
            with patch("eevee.research.engine.cli", return_value="fake"):
                ablation = engine.run_hypothesis("study", node["id"], "Control a single feature.",
                                                 goal="Remove only the feature.", from_attempt_id="candidate",
                                                 purpose="ablation", verification_evaluation={
                                                     "mode": "number", "command": "score another period", "split": "confirm"})
                await asyncio.wait_for(engine.workers[ablation["id"]], 3)
            ablation = engine.lookup("attempt", ablation["id"])
            self.assertEqual(calls[1:], [("confirm", source["artifact"]), ("confirm", source["base"])])
            self.assertEqual(ablation["observation"]["control_observation"]["score"], 2)
            self.assertEqual(ablation["observation"]["comparisons"]["starting_attempt"]["improvement"], -1)
            self.assertFalse(measured_change(ablation))

    async def test_invalid_reserved_predictions_are_saved_as_undetermined(self):
        with tempfile.TemporaryDirectory() as directory:
            engine, _ = self.setup_study(directory, finished=True)
            self.addAsyncCleanup(engine.close)
            engine.freeze("study", "candidate")
            root = Path(directory)
            (root / "grader.py").write_text("# The grader is mocked.\n")
            bundle = root / "private.json"
            bundle.write_text(json.dumps({"split": "reserved", "input": [], "expected": [],
                                          "command": ["python", "predict.py"], "grader": "grader.py"}))

            async def predict(workspace, _command, _data, *, timeout):
                return b"[]" if (workspace / "prediction.txt").read_text() == "1" else b"not JSON"

            async def ready():
                return {"runtime": "test"}

            with (patch("eevee.evaluation.holdout.NativeRunner", return_value=SimpleNamespace(prepare=ready, predict_project=predict)),
                  patch("eevee.evaluation.holdout.capture", return_value=CommandResult(0, b"0", b""))):
                report = await finalize_run(engine.project, engine.directory, "study", bundle)
            self.assertEqual(report["status"], "undetermined")
            self.assertEqual(report["baseline_result"]["score"], 0)
            self.assertIsNone(report["candidate_result"]["score"])
            self.assertNotIn("selected_artifact", report)
            self.assertEqual(await finalize_run(engine.project, engine.directory, "study", None), report)
