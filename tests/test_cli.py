import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from eevee.cli import main


class StartupTests(unittest.TestCase):
    def test_bare_command_and_run_select_the_same_default_outside_a_tty(self):
        project = Path.cwd().resolve()
        connection = MagicMock()
        client = connection.__enter__.return_value
        client.post.return_value.json.return_value = {"channel": "interface"}

        with (
            patch("eevee.cli.sys.stdin.isatty", return_value=False),
            patch("eevee.cli.sys.stdout.isatty", return_value=False),
            patch("eevee.cli.shutil.which", return_value="/test/codex"),
            patch("eevee.cli.ensure_service", return_value=Path("/test/eevee.sock")) as service,
            patch("eevee.cli.transport", return_value=connection),
            patch("eevee.cli.os.chdir"),
            patch("eevee.cli.os.execve") as launch,
        ):
            self.assertEqual(main([]), 0)
            service.assert_called_once_with(project)
            client.post.assert_called_once_with("/v1/channels", json={"provider": "codex", "model": None})
            default_launch = launch.call_args
            self.assertEqual(default_launch.args[0], "/test/codex")

            self.assertEqual(main(["run"]), 0)
            self.assertEqual(launch.call_args, default_launch)
