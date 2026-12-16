"""Measure a candidate workspace with the operator's development evaluator."""

import json
import math
import os
import shutil
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

from .artifacts import protected_inputs
from .sandbox import ExperimentError, SandboxError, capture


DEFAULT_RUNNER = "local"
SANDBOX_RUNNER = "codex-sandbox"
RUNNERS = (DEFAULT_RUNNER, SANDBOX_RUNNER)


def validate_runner(runner: str) -> str:
    if runner not in RUNNERS:
        raise ValueError(f"Choose a development evaluation runner from {', '.join(RUNNERS)}.")
    return runner


def stored_runner(evaluation: dict) -> str:
    # Before runner selection every saved evaluation used the offline sandbox.
    return validate_runner(evaluation.get("runner", SANDBOX_RUNNER))


def _sandbox_command(workspace: Path, argv: list[str]) -> list[str]:
    codex = shutil.which("codex")
    if codex is None:
        raise SandboxError("The selected codex-sandbox evaluation runner requires Codex CLI.")
    config = 'permissions.eevee-project={filesystem={":root"="read",' + json.dumps(str(workspace)) + (
        '="write"},network={enabled=false}}')
    return [codex, "sandbox", "-P", "eevee-project", "-C", str(workspace), "-c", config, "--", *argv]


@dataclass(frozen=True)
class ProjectObservation:
    id: str
    candidate_id: str
    outcome: str
    score: float | None = None
    delta_from_baseline: float | None = None
    error: str | None = None
    metrics: dict[str, int | float] = field(default_factory=dict)
    checks: dict[str, dict[str, str]] = field(default_factory=dict)
    failure_kind: str | None = None
    summary: str | None = None


async def evaluate_project(workspace: Path, evaluation: dict, observation_id: str,
                           node: str, timeout: float | None) -> ProjectObservation:
    command = evaluation.get("command")
    if not command:
        return ProjectObservation(observation_id, node, "unscored")
    argv = ["/bin/sh", "-c", command]
    inherited = {
        "HOME", "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "UV_PYTHON_INSTALL_DIR"
    }
    if stored_runner(evaluation) == SANDBOX_RUNNER:
        argv = _sandbox_command(workspace, argv)
    else:
        inherited.update({"SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"})
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
            inherited.update((key, key.lower()))
    env = {key: value for key, value in os.environ.items() if key in inherited}
    env.update({"UV_CACHE_DIR": str(workspace / ".uv-cache"), "PYTHONDONTWRITEBYTECODE": "1"})
    try:
        result = await capture(argv, cwd=workspace, env=env, timeout=timeout, output_limit=2 * 1024 * 1024)
    except TimeoutError:
        message = "Evaluator timed out." if timeout is None else f"Evaluator timed out after {timeout:g}s."
        return ProjectObservation(observation_id, node, "execution_error",
                                  error=message, failure_kind="timeout")
    except (OSError, ExperimentError) as error:
        kind = "launch_error" if isinstance(error, OSError) else "output_error"
        return ProjectObservation(observation_id, node, "execution_error",
                                  error=str(error) or type(error).__name__, failure_kind=kind)
    if evaluation["mode"] == "exit_code":
        return ProjectObservation(observation_id, node, "passed" if result.code == 0 else "failed",
                                  float(result.code == 0),
                                  error=result.stderr.decode(errors="replace")[-1200:] if result.code else None)
    if result.code:
        return ProjectObservation(observation_id, node, "execution_error", failure_kind="nonzero_exit",
                                  error=f"Evaluator exited {result.code}: {result.stderr.decode(errors='replace')[-1200:]}")
    return parse_observation(result.stdout, evaluation["mode"], observation_id, node)


def parse_observation(output, mode, observation_id, node):
    lines = output.decode(errors="replace").strip().splitlines()
    try:
        payload = json.loads(lines[-1])
    except (IndexError, ValueError, RecursionError):
        payload = None
    metrics, checks = evaluator_details(payload) if isinstance(payload, dict) else ({}, {})
    summary = payload.get("summary") if isinstance(payload, dict) else None
    summary = summary.strip() if isinstance(summary, str) and summary.strip() else None
    if mode == "observations":
        if metrics or checks or summary:
            return ProjectObservation(observation_id, node, "observed", metrics=metrics, checks=checks, summary=summary)
        error = "Evaluator must print a JSON object with metrics, checks, or a summary on its last line"
    else:
        value = payload.get("score") if isinstance(payload, dict) else payload
        if finite_number(value):
            return ProjectObservation(observation_id, node, "measured", value, metrics=metrics, checks=checks, summary=summary)
        error = "Evaluator must print a finite score or a JSON object with score on its last line"
    return ProjectObservation(observation_id, node, "execution_error", error=error, failure_kind="invalid_output")


def finite_number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def evaluator_details(payload):
    metrics = payload.get("metrics")
    metrics = {name: value for name, value in metrics.items() if finite_number(value)} if isinstance(metrics, dict) else {}
    checks = {}
    supplied = payload.get("checks")
    if isinstance(supplied, dict):
        for name, check in supplied.items():
            if not isinstance(check, dict):
                continue
            status = check.get("status")
            if status not in ("passed", "failed", "not_assessed"):
                continue
            entry = {"status": status}
            if isinstance(check.get("evidence"), str):
                entry["evidence"] = check["evidence"]
            checks[name] = entry
    return metrics, checks


def evaluation_contract_id(evaluation, manifest):
    contract = {
        "command": evaluation.get("command"), "mode": evaluation["mode"],
        "direction": evaluation.get("direction", "maximize"), "metric": evaluation.get("metric"),
        "split": evaluation.get("split"), "timeout_seconds": evaluation.get("timeout_seconds", 300),
        "protected": protected_inputs(manifest, evaluation.get("protected_paths", ())),
    }
    # Preserve the original sandbox contract hash for resumption and result reuse.
    runner = stored_runner(evaluation)
    if runner != SANDBOX_RUNNER:
        contract["runner"] = runner
    return sha256(json.dumps(contract, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
