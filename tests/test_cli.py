import io
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import MagicMock, patch

from eevee.cli import main


class StartupTests(unittest.TestCase):
    def test_older_service_warning_and_no_silent_sandbox_downgrade(self):
        connection = MagicMock()
        response = connection.__enter__.return_value.post.return_value
        with (
            patch("eevee.cli.shutil.which", return_value="/test/claude"),
            patch("eevee.cli.find_spec", return_value=object()),
            patch("eevee.cli.ensure_service", return_value=Path("/test/eevee.sock")),
            patch("eevee.cli.transport", return_value=connection),
            patch("eevee.cli.os.chdir"),
            patch("eevee.cli.os.execve") as launch,
            redirect_stderr(io.StringIO()) as messages,
        ):
            response.json.return_value = {"channel": "legacy", "language": "en"}
            self.assertEqual(main(["--provider", "claude"]), 0)
            self.assertIn("Restart", messages.getvalue())
            response.json.return_value = {"channel": "wrong", "language": "en", "evaluation_runner": "local"}
            with self.assertRaises(SystemExit):
                main(["--provider", "claude", "--evaluation-runner", "codex-sandbox"])
            launch.assert_called_once()

    def test_bare_command_and_run_select_the_same_default_outside_a_tty(self):
        project = Path.cwd().resolve()
        connection = MagicMock()
        client = connection.__enter__.return_value
        client.post.side_effect = lambda url, json: MagicMock(json=lambda: {"channel": "interface", **json})

        with (
            patch("eevee.cli.sys.stdin.isatty", return_value=False),
            patch("eevee.cli.sys.stdout.isatty", return_value=False),
            patch("eevee.cli.shutil.which", return_value="/test/codex"),
            patch("eevee.cli.find_spec", return_value=object()),
            patch("eevee.cli.ensure_service", return_value=Path("/test/eevee.sock")) as service,
            patch("eevee.cli.transport", return_value=connection),
            patch("eevee.cli.os.chdir"),
            patch("eevee.cli.os.execve") as launch,
        ):
            self.assertEqual(main([]), 0)
            service.assert_called_once_with(project)
            defaults = {"provider": "codex", "model": None, "language": "en", "evaluation_runner": "local"}
            client.post.assert_called_once_with("/v1/channels", json=defaults)
            default_launch = launch.call_args
            self.assertEqual(default_launch.args[0], "/test/codex")
            self.assertIn('approvals_reviewer="auto_review"', default_launch.args[1])
            self.assertFalse(any(arg.startswith(("approval_policy=", "sandbox_mode=")) for arg in default_launch.args[1]))

            self.assertEqual(main(["run"]), 0)
            self.assertEqual(launch.call_args, default_launch)
            self.assertEqual(main(["run", "--max-attempts", "10"]), 0)
            client.post.assert_called_with("/v1/channels", json=defaults | {"max_attempts": 10})
            self.assertEqual(launch.call_args, default_launch)

            self.assertEqual(main(["--", "-c", 'approvals_reviewer="user"']), 0)
            self.assertEqual(launch.call_args.args[1][-2:], ["-c", 'approvals_reviewer="user"'])
            self.assertEqual(main(["--provider", "claude"]), 0)
            self.assertNotIn('approvals_reviewer="auto_review"', launch.call_args.args[1])
            self.assertEqual(main(["--provider", "claude", "--evaluation-runner", "codex-sandbox"]), 0)
            client.post.assert_called_with("/v1/channels", json=defaults | {
                "provider": "claude", "evaluation_runner": "codex-sandbox"})
            for flag in ("--lang", "--language"):
                for provider in ("codex", "claude"):
                    self.assertEqual(main([flag, "ja", "--provider", provider]), 0)
                    client.post.assert_called_with("/v1/channels", json=defaults | {"provider": provider, "language": "ja"})
                    self.assertIn(f"hook {provider} ja", " ".join(launch.call_args.args[1]))
