"""Resolve coding agents and pass Eevee's MCP registration to their native CLIs."""

import json
import shutil
import sys


AUTH_OVERRIDES = {
    "codex": ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL"),
    "claude": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
               "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
               "CLAUDE_CODE_USE_FOUNDRY"),
}


def cli(provider: str) -> str:
    if provider not in AUTH_OVERRIDES:
        raise ValueError(f"Unknown provider: {provider}")
    executable = shutil.which(provider)
    if executable is None:
        raise ValueError(f"Install and sign in to {provider} to use it in Eevee")
    return executable


def stdio_mcp_arguments(provider: str, name: str, arguments: list[str]) -> list[str]:
    if provider == "codex":
        prefix = f"mcp_servers.{name}"
        return ["-c", f"{prefix}.command={json.dumps(sys.executable)}",
                "-c", f"{prefix}.args={json.dumps(arguments)}"]
    return ["--mcp-config", json.dumps({"mcpServers": {name: {
        "type": "stdio", "command": sys.executable, "args": arguments,
    }}})]
