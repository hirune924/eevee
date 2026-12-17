"""Launch ordinary Codex or Claude Code with the Eevee session bridge."""

import argparse
import asyncio
import json
import os
import shlex
import shutil
import sys
import tomllib
from importlib.util import find_spec
from pathlib import Path

import httpx

from .agents.cli import AUTH_OVERRIDES, cli, stdio_mcp_arguments
from .agents.permissions import SECONDARY_CLAUDE_MODES
from .evaluation.development import DEFAULT_RUNNER, RUNNERS, SANDBOX_RUNNER
from .language import DEFAULT_LANGUAGE, add_language_option
from .research.routing import DEFAULT_SECONDARY_RATIO, secondary_config
from .transport import INTERFACE_CHANNEL, ensure_service, transport


def codex_search_override(arguments):
    """Propagate explicit search preferences independently of shell network access."""
    mode = None
    args = iter(arguments)
    for arg in args:
        if arg == "--":
            break
        if arg == "--search":
            mode = "live"
        elif arg in ("-c", "--config") or arg.startswith(("--config=", "-c=")):
            setting = next(args, "") if "=" not in arg else arg.split("=", 1)[1]
            key, _, value = setting.partition("=")
            if key.strip() == "web_search":
                try:
                    mode = tomllib.loads(setting)["web_search"]
                except tomllib.TOMLDecodeError:
                    mode = value.strip()
    return mode if mode in ("live", "indexed", "cached", "disabled") else None


def native_command(provider, socket, channel, model, language=DEFAULT_LANGUAGE):
    args = ["-m", "eevee.run_bridge", "interface", str(socket), channel]
    command = [cli(provider), *stdio_mcp_arguments(provider, "eevee", args)]
    hook = shlex.join([sys.executable, "-m", "eevee.run_bridge", "hook", provider, language])
    if provider == "codex":
        rules = '[{hooks=[{type="command",command=' + json.dumps(hook) + ',timeout=5}]}]'
        # Set only the reviewer. Native overrides passed after -- take precedence.
        # The service reads the effective reviewer from the Interface turn on start and resume.
        command.extend(("-c", 'approvals_reviewer="auto_review"',
                        "-c", f"hooks.SessionStart={rules}",
                        "-c", 'mcp_servers.eevee.tools.research_review.approval_mode="approve"'))
    else:
        rules = [{"hooks": [{"type": "command", "command": hook, "timeout": 5}]}]
        hooks = {event: rules for event in ("SessionStart", "UserPromptSubmit")}
        command.extend(("--settings", json.dumps({"hooks": hooks})))
    if model:
        command.extend(("--model", model))
    return command


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["view"]:
        from .viewer import main as view

        return view(argv[1:])
    explicit_run = argv[:1] == ["run"]
    if explicit_run:
        argv = argv[1:]
    parser = argparse.ArgumentParser(
        prog="eevee run" if explicit_run else "eevee",
        description="Open Codex or Claude Code with Eevee research.",
        epilog="Use 'eevee view' for the research viewer. Pass native CLI options or resume commands after --.",
    )
    parser.add_argument("--provider", choices=("codex", "claude"))
    parser.add_argument("--cwd", type=Path, default=Path.cwd())
    parser.add_argument("--model")
    add_language_option(parser)
    parser.add_argument("--secondary", choices=("codex", "claude"),
                        help="second provider for Executors and strategy reviews in new studies")
    parser.add_argument("--secondary-model", help="model for the second provider (default: its native model)")
    parser.add_argument("--secondary-permission-mode", choices=SECONDARY_CLAUDE_MODES,
                        help="Claude secondary permission mode (default: follow Codex's reviewer)")
    parser.add_argument("--secondary-ratio", type=float, metavar="FRACTION",
                        help=f"target share of Executor assignments (default {DEFAULT_SECONDARY_RATIO}, 0 for reviews only)")
    parser.add_argument("--max-attempts", type=int, help="maximum Executor dispatches for a new study (default unlimited)")
    parser.add_argument("--compute-slots", type=int, metavar="N",
                        help="concurrent compute-intensive jobs and evaluations per study (default unlimited)")
    parser.add_argument("--evaluation-runner", choices=RUNNERS,
                        help="development evaluation for new studies: local (default, trusted projects only) "
                             "or codex-sandbox (offline, requires Codex CLI)")
    parser.add_argument("--finalize", metavar="STUDY_ID", help="score a frozen candidate or read its final status")
    parser.add_argument("--holdout", type=Path, help="operator-side JSON bundle for --finalize")
    parser.add_argument("prompt", nargs="?")
    split = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:split])
    if args.secondary_permission_mode and args.secondary != "claude":
        parser.error("--secondary-permission-mode requires --secondary claude")
    if args.compute_slots is not None and (args.compute_slots < 1 or args.finalize):
        parser.error("--compute-slots requires a positive integer for research")
    if not args.secondary and (args.secondary_model is not None or args.secondary_ratio is not None):
        parser.error("--secondary-model and --secondary-ratio require --secondary")
    if args.max_attempts is not None and (args.max_attempts < 1 or args.finalize):
        parser.error("--max-attempts requires a positive integer and a new study")
    project = args.cwd.expanduser().resolve()
    if not project.is_dir():
        parser.error(f"No such project directory: {project}")
    if args.finalize:
        from .evaluation.holdout import finalize_run
        from .evaluation.sandbox import SandboxError

        if args.evaluation_runner:
            parser.error("--evaluation-runner applies only to development evaluation in new studies")
        if args.prompt or args.provider or args.model or args.secondary or split != len(argv):
            parser.error("--finalize runs locally without native chat options")
        try:
            report = asyncio.run(finalize_run(project, project / ".eevee" / "service", args.finalize, args.holdout))
        except (OSError, ValueError, SyntaxError, SandboxError) as error:
            parser.error(str(error))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["status"] != "undetermined" else 1
    if args.holdout:
        parser.error("--holdout requires --finalize")
    provider = args.provider or ("codex" if shutil.which("codex") else "claude")
    try:
        settings = {"provider": provider, "model": args.model, "language": args.language,
                    "evaluation_runner": args.evaluation_runner or DEFAULT_RUNNER}
        if args.compute_slots is not None:
            settings["compute_slots"] = args.compute_slots
        if args.secondary:
            secondary = {"provider": args.secondary, "model": args.secondary_model}
            if args.secondary_permission_mode:
                secondary["permission_mode"] = args.secondary_permission_mode
            if args.secondary_ratio is not None:
                secondary["ratio"] = args.secondary_ratio
            settings["secondary"] = secondary_config(provider, secondary)
        if "claude" in (provider, args.secondary) and find_spec("claude_agent_sdk") is None:
            parser.error("Install Claude support with uv sync --extra claude or launch with uv run --extra claude.")
        cli(provider)
        if args.secondary:
            cli(args.secondary)
        socket = ensure_service(project)
        with transport(socket) as client:
            if args.max_attempts is not None:
                settings["max_attempts"] = args.max_attempts
            if provider == "codex" and (search := codex_search_override(argv[split + 1:])):
                settings["web_search"] = search
            response = client.post("/v1/channels", json=settings)
            response.raise_for_status()
        data = response.json()
        if args.compute_slots and data.get("compute_slots") != args.compute_slots:
            parser.error("This service did not enable compute scheduling. Pause active work and restart the service.")
        if "evaluation_runner" not in data and settings["evaluation_runner"] != SANDBOX_RUNNER:
            print("This project's older Eevee service still runs development evaluations in the offline Codex "
                  "sandbox. Restart it after active work finishes to enable local evaluation.", file=sys.stderr)
        elif data.get("evaluation_runner", SANDBOX_RUNNER) != settings["evaluation_runner"]:
            parser.error("The project's Eevee service did not select the requested development evaluation runner.")
        if args.secondary and data.get("secondary") != settings["secondary"]:
            parser.error("This project's running Eevee service did not accept the hybrid settings. "
                         "Restart the service after active work finishes, then try again.")
        if args.secondary == "claude" and "secondary_permission_mode" not in data:
            print("The running service still uses manual review for secondary Claude sessions. "
                  "Pause active work and restart the service to enable automatic review.", file=sys.stderr)
        # Existing studies must stay accessible while an older, Japanese-only service is busy.
        language = data.get("language", "ja")
        if language != args.language:
            print("This project is still running an older Japanese-only Eevee service. "
                  "Restart it after active work finishes to enable English for new studies.", file=sys.stderr)
        channel = data["channel"]
        command = native_command(provider, socket, channel, args.model, language)
    except (OSError, RuntimeError, ValueError, httpx.HTTPError) as error:
        parser.error(str(error))
    command.extend(argv[split + 1:])
    if args.prompt:
        command.extend(("--", args.prompt))
    overrides = AUTH_OVERRIDES[provider] + AUTH_OVERRIDES.get(args.secondary, ())
    env = {key: value for key, value in os.environ.items() if key not in overrides}
    env[INTERFACE_CHANNEL] = channel
    os.chdir(project)
    os.execve(command[0], command, env)
    return 0
