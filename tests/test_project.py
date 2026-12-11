import unittest
from pathlib import Path
from unittest.mock import patch

from eevee.evaluation.artifacts import protected_inputs
from eevee.evaluation.sandbox import CommandResult
from eevee.evaluation.development import evaluate_project


class ProjectTests(unittest.IsolatedAsyncioTestCase):
    async def test_project_score_preserves_metric_units_and_diagnostics(self):
        evaluation = {"command": "check", "mode": "number", "direction": "minimize"}
        output = b'log\n{"score": 5, "metrics": {"finite": 3, "unknown": NaN}, "checks": {"ignored": 4}}\n'
        with patch("eevee.evaluation.development.capture", return_value=CommandResult(0, output, b"")):
            raw = await evaluate_project("unused", Path.cwd(), evaluation, "observation", "node", 1)
        self.assertEqual(raw.score, 5)
        self.assertEqual(raw.metrics, {"finite": 3})
        self.assertEqual(raw.checks, {})
        for status, expected_score in ((0, 1), (1, 0)):
            with patch("eevee.evaluation.development.capture", return_value=CommandResult(status, b"", b"")):
                result = await evaluate_project("unused", Path.cwd(), evaluation | {"mode": "exit_code"},
                                                "observation", "node", 1)
            self.assertEqual(result.score, expected_score)

    def test_protected_project_directory_includes_nested_data_and_link_targets(self):
        manifest = {"data": {"dir": True}, "data/dev": {"dir": True}, "data/dev/rows.csv": {"blob": "1"},
                    "eval.py": {"link": "scoring.py"}, "scoring.py": {"blob": "2"}}
        paths = ["data", "eval.py"]
        before = protected_inputs(manifest, paths)
        changed_rows = protected_inputs(manifest | {"data/dev/rows.csv": {"blob": "changed"}}, paths)
        changed_evaluator = protected_inputs(manifest | {"scoring.py": {"blob": "changed"}}, paths)
        self.assertNotEqual(before["data"], changed_rows["data"])
        self.assertNotEqual(before["eval.py"], changed_evaluator["eval.py"])
