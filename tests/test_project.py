import asyncio
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from eevee.evaluation.artifacts import protected_inputs
from eevee.evaluation.sandbox import CommandResult, SandboxError
from eevee.evaluation.development import evaluate_project, evaluation_contract_id


class ProjectTests(unittest.IsolatedAsyncioTestCase):
    async def test_project_score_preserves_metric_units_and_diagnostics(self):
        evaluation = {"command": "check", "mode": "number", "direction": "minimize", "runner": "local"}
        output = b'log\n{"score": 5, "metrics": {"finite": 3, "unknown": NaN}, "checks": {"ignored": 4}}\n'
        with patch("eevee.evaluation.development.capture", return_value=CommandResult(0, output, b"")):
            raw = await evaluate_project(Path.cwd(), evaluation, "observation", "node", 1)
        self.assertEqual(raw.score, 5)
        self.assertEqual(raw.metrics, {"finite": 3})
        self.assertEqual(raw.checks, {})
        for status, expected_score in ((0, 1), (1, 0)):
            with patch("eevee.evaluation.development.capture", return_value=CommandResult(status, b"", b"")):
                result = await evaluate_project(Path.cwd(), evaluation | {"mode": "exit_code"},
                                                "observation", "node", 1)
            self.assertEqual(result.score, expected_score)

    async def test_local_evaluator_can_use_network_without_codex(self):
        async def metric(reader, writer):
            await reader.readline()
            writer.write(b"42\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_server(metric, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with tempfile.TemporaryDirectory() as directory:
                workspace = Path(directory)
                (workspace / "evaluate.py").write_text(
                    "import os, socket, sys\n"
                    "assert 'ANTHROPIC_API_KEY' not in os.environ\n"
                    "assert os.environ['NO_PROXY'] == 'localhost'\n"
                    "with socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=3) as client:\n"
                    "    client.sendall(b'metric\\n')\n"
                    "    print(client.makefile().readline().strip())\n")
                config = {"runner": "local", "mode": "number",
                          "command": shlex.join([sys.executable, "evaluate.py", str(port)])}
                with patch.dict(os.environ, PATH=directory, ANTHROPIC_API_KEY="test", NO_PROXY="localhost"), \
                        patch("shutil.which", side_effect=AssertionError("unexpected CLI lookup")):
                    result = await evaluate_project(workspace, config, "obs", "node", 5)
                self.assertEqual(result.score, 42, result.error)

    async def test_offline_and_legacy_evaluations_never_fall_back_to_host(self):
        legacy = {"mode": "number", "command": "check", "timeout_seconds": None}
        sandbox = legacy | {"runner": "codex-sandbox"}
        self.assertEqual(evaluation_contract_id(legacy, {}), evaluation_contract_id(sandbox, {}))
        self.assertNotEqual(evaluation_contract_id(legacy, {}),
                            evaluation_contract_id(legacy | {"runner": "local"}, {}))
        for config in (legacy, sandbox):
            with patch("shutil.which", return_value=None), patch("eevee.evaluation.development.capture") as run:
                with self.assertRaises(SandboxError):
                    await evaluate_project(Path.cwd(), config, "obs", "node", 1)
                run.assert_not_awaited()
            with patch("shutil.which", return_value="/bin/codex"), \
                    patch("eevee.evaluation.development.capture", return_value=CommandResult(0, b"3", b"")) as run:
                result = await evaluate_project(Path.cwd(), config, "obs", "node", 1)
                self.assertEqual(result.score, 3)
                args = run.await_args.args[0]
                self.assertEqual(args[:2], ["/bin/codex", "sandbox"])
                self.assertIn("network={enabled=false}", args[args.index("-c") + 1])
                self.assertEqual(args[-4:], ["--", "/bin/sh", "-c", "check"])

    def test_protected_project_directory_includes_nested_data_and_link_targets(self):
        manifest = {"data": {"dir": True}, "data/dev": {"dir": True}, "data/dev/rows.csv": {"blob": "1"},
                    "eval.py": {"link": "scoring.py"}, "scoring.py": {"blob": "2"}}
        paths = ["data", "eval.py"]
        before = protected_inputs(manifest, paths)
        changed_rows = protected_inputs(manifest | {"data/dev/rows.csv": {"blob": "changed"}}, paths)
        changed_evaluator = protected_inputs(manifest | {"scoring.py": {"blob": "changed"}}, paths)
        self.assertNotEqual(before["data"], changed_rows["data"])
        self.assertNotEqual(before["eval.py"], changed_evaluator["eval.py"])
