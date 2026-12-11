"""Operator-side scoring for a research selection frozen by the service."""

import asyncio
import fcntl
import json
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from ..research.store import RunStore, encode
from .artifacts import Snapshots
from .development import finite_number
from .sandbox import ExperimentError, NativeRunner, PYTHON, capture


FINAL_OUTCOMES = {"adopted", "baseline_retained", "undetermined"}


def read_holdout(path: Path, project: Path, frozen: dict, artifacts: Snapshots) -> tuple[dict, dict]:
    path = path.resolve()
    if path.is_relative_to(project.resolve()):
        raise ValueError("Bring the holdout bundle from outside the research project after freezing.")
    raw = path.read_bytes()
    bundle_digest = sha256(raw).hexdigest()
    for digest in {frozen["baseline"], frozen["candidate"]}:
        if any(entry.get("blob") == bundle_digest for entry in artifacts.manifest(digest).values()):
            raise ValueError("This holdout bundle was already included in a research snapshot.")
    bundle = json.loads(raw)
    if not isinstance(bundle, dict) or not all(key in bundle for key in ("input", "expected", "split", "command", "grader")):
        raise ValueError("The holdout bundle requires input, expected, split, command and grader.")
    command = bundle["command"]
    if not isinstance(command, list) or not command or any(not isinstance(word, str) or not word.strip() for word in command):
        raise ValueError("Set command to a list of arguments for the frozen predictor.")
    split = bundle["split"]
    if not isinstance(split, str) or not split.strip() or split.strip() == (frozen["search_split"] or "").strip():
        raise ValueError("Give the reserved split a name distinct from the development split.")
    if not isinstance(bundle["grader"], str) or not bundle["grader"].strip():
        raise ValueError("Give the path to a trusted Python grader.")
    grader = (path.parent / bundle["grader"]).read_text(encoding="utf-8")
    compile(grader, "<holdout grader>", "exec")
    timeout = bundle.get("timeout_seconds", 60)
    margin = bundle.get("minimum_improvement", 0)
    if not finite_number(timeout) or timeout <= 0 or not finite_number(margin) or margin < 0:
        raise ValueError("Use a positive holdout timeout and a nonnegative minimum improvement.")
    # Canonicalize the data before starting either process, and keep it out of the ledger.
    payload = {"input": bundle["input"], "expected": bundle["expected"]}
    contract = {"split": split.strip(), "metric": frozen["metric"], "direction": frozen["direction"],
                "minimum_improvement": margin, "timeout_seconds": timeout,
                "command": command, "grader_sha256": sha256(grader.encode()).hexdigest(),
                "data_sha256": sha256(encode(payload).encode()).hexdigest()}
    contract["id"] = sha256(encode(contract).encode()).hexdigest()
    return contract, payload | {"grader": grader}


async def score_snapshot(artifacts, digest, runner, contract, payload):
    with TemporaryDirectory(prefix="eevee-final-candidate-") as directory:
        workspace = Path(directory).resolve()
        try:
            await asyncio.to_thread(artifacts.restore, digest, workspace)
        except (OSError, ValueError):
            return {"score": None, "error": "Could not restore the frozen artifact."}
        try:
            response = await runner.predict_project(workspace, contract["command"], encode(payload["input"]).encode(),
                                                    timeout=contract["timeout_seconds"])
            predictions = json.loads(response)
            grading_input = encode({"predictions": predictions, "expected": payload["expected"]}).encode()
        except (ValueError, RecursionError, TimeoutError, ExperimentError):
            return {"score": None, "error": "The frozen predictor failed or returned invalid JSON."}
    # The grader is operator-supplied code. Run it outside the candidate workspace.
    with TemporaryDirectory(prefix="eevee-final-grader-") as directory:
        try:
            result = await capture([PYTHON, "-I", "-B", "-c", payload["grader"]], cwd=Path(directory),
                                   env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"}, data=grading_input,
                                   timeout=contract["timeout_seconds"])
            score = json.loads(result.stdout)
            if result.code or not finite_number(score):
                raise ValueError
        except (ValueError, RecursionError, TimeoutError, ExperimentError):
            return {"score": None, "error": "The trusted grader failed or did not return a finite score."}
    return {"score": score}


async def finalize_run(project: Path, directory: Path, run_id: str, holdout: Path | None) -> dict:
    if not run_id or not run_id.isascii() or not run_id.isalnum():
        raise ValueError("Use the Eevee study ID.")
    if not (directory / "runs.sqlite3").is_file():
        raise ValueError("No saved Eevee studies in this project.")
    store = RunStore(directory / "runs.sqlite3")
    try:
        frozen = store.get("final", run_id)
        if frozen is None:
            raise ValueError("Freeze a candidate through the study's conversation first.")
        if holdout is None:
            return frozen
        with (directory / f"final-{run_id}.study.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("The study is currently being finalized") from error
            report = store.get("final", run_id)
            artifacts = Snapshots(directory / "artifacts")
            contract, payload = read_holdout(holdout, project, report, artifacts)
            if report.get("holdout_contract") and report["holdout_contract"] != contract:
                raise ValueError("This study already bound a different holdout contract.")
            if report["status"] in FINAL_OUTCOMES:
                return report
            runner = NativeRunner()
            runtime = await runner.prepare()
            previous = report.get("holdout_runtime")
            if previous and previous.get("runtime") == "codex-seatbelt-v1":
                # Older builds recorded unrelated demo-launcher metadata with this runtime.
                previous = {key: value for key, value in previous.items() if key not in {"launcher_sha256", "limits"}}
            if previous is not None and previous != runtime:
                raise ValueError("Resume the interrupted final evaluation with the original runtime.")
            report = report | {"status": "evaluating", "holdout_contract": contract, "holdout_runtime": runtime}
            store.put("final", report, "final.evaluating")
            if "baseline_result" not in report:
                report["baseline_result"] = await score_snapshot(artifacts, report["baseline"], runner, contract, payload)
                store.put("final", report, "final.baseline_measured")
            baseline = report["baseline_result"]
            candidate = baseline
            if report["baseline"] != report["candidate"]:
                candidate = await score_snapshot(artifacts, report["candidate"], runner, contract, payload)
            report["candidate_result"] = candidate
            if baseline["score"] is None or candidate["score"] is None:
                report["status"] = "undetermined"
            else:
                improvement = candidate["score"] - baseline["score"]
                if report["direction"] == "minimize":
                    improvement = -improvement
                if finite_number(improvement):
                    report["improvement"] = improvement
                    report["status"] = "adopted" if improvement > contract["minimum_improvement"] else "baseline_retained"
                    report["selected_artifact"] = report["candidate"] if report["status"] == "adopted" else report["baseline"]
                else:
                    report["status"] = "undetermined"
            store.put("final", report, "final.completed")
            return report
    finally:
        store.db.close()
