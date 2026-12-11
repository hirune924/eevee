"""Launch ordinary Codex or Claude Code with the Eevee session bridge."""

import argparse
import asyncio
import json
import os
import shlex
import shutil
import sys
from importlib.util import find_spec
from pathlib import Path

import httpx

from .agents.cli import AUTH_OVERRIDES, cli, stdio_mcp_arguments
from .transport import INTERFACE_CHANNEL, ensure_service, transport


def native_command(provider, socket, channel, model):
    args = ["-m", "eevee.run_bridge", "interface", str(socket), channel]
    command = [cli(provider), *stdio_mcp_arguments(provider, "eevee", args)]
    hook = shlex.join([sys.executable, "-m", "eevee.run_bridge", "hook", provider])
    if provider == "codex":
        rules = '[{hooks=[{type="command",command=' + json.dumps(hook) + ',timeout=5}]}]'
        command.extend(("-c", f"hooks.SessionStart={rules}",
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
    explicit_run = argv[:1] == ["run"]
    if explicit_run:
        argv = argv[1:]
    parser = argparse.ArgumentParser(
        prog="eevee run" if explicit_run else "eevee",
        description="Open Codex or Claude Code with Eevee research.",
        epilog="Pass native CLI options or resume commands after --.",
    )
    parser.add_argument("--provider", choices=("codex", "claude"))
    parser.add_argument("--cwd", type=Path, default=Path.cwd())
    parser.add_argument("--model")
    parser.add_argument("--finalize", metavar="STUDY_ID", help="score a frozen candidate or read its final status")
    parser.add_argument("--holdout", type=Path, help="operator-side JSON bundle for --finalize")
    parser.add_argument("prompt", nargs="?")
    split = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:split])
    project = args.cwd.expanduser().resolve()
    if not project.is_dir():
        parser.error(f"No such project directory: {project}")
    if args.finalize:
        from .evaluation.holdout import finalize_run
        from .evaluation.sandbox import SandboxError

        if args.prompt or args.provider or args.model or split != len(argv):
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
    if provider == "claude" and find_spec("claude_agent_sdk") is None:
        parser.error("Install Claude support with uv sync --extra claude or launch with uv run --extra claude.")
    try:
        cli(provider)
        socket = ensure_service(project)
        with transport(socket) as client:
            response = client.post("/v1/channels", json={"provider": provider, "model": args.model})
            response.raise_for_status()
        channel = response.json()["channel"]
        command = native_command(provider, socket, channel, args.model)
    except (OSError, RuntimeError, ValueError, httpx.HTTPError) as error:
        parser.error(str(error))
    command.extend(argv[split + 1:])
    if args.prompt:
        command.extend(("--", args.prompt))
    overrides = AUTH_OVERRIDES[provider]
    env = {key: value for key, value in os.environ.items() if key not in overrides}
    env[INTERFACE_CHANNEL] = channel
    os.chdir(project)
    os.execve(command[0], command, env)
    return 0
