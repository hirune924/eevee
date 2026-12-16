"""Local subprocess capture and the macOS sandbox for frozen candidates."""

import asyncio
import json
import os
import platform
import shutil
import signal
import sys
from contextlib import suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

class ExperimentError(Exception):
    """A subprocess could not produce a usable result."""


class SandboxError(Exception):
    """Evaluation isolation is unavailable."""


WALL_SECONDS = 20
OUTPUT_BYTES = 8192


PROFILE = "eevee-local"
PYTHON = str(Path(sys.executable).resolve())
_PYTHON_ROOT = str(Path(sys.base_prefix).resolve())
_PROBE = """\
import socket
import sys
from pathlib import Path

hidden = Path(sys.argv[1])
checks = (
    (lambda: hidden.read_text(), 'read outside workspace'),
    (lambda: hidden.write_text('modified'), 'write outside workspace'),
)
for action, description in checks:
    try:
        action()
    except PermissionError:
        pass
    else:
        raise RuntimeError(description + ' was allowed')
try:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
except PermissionError:
    pass
else:
    raise RuntimeError('network access was allowed')
if sys.argv[2] == 'write':
    Path('inside.txt').write_text('ok')
else:
    try:
        Path('inside.txt').write_text('modified')
    except PermissionError:
        pass
    else:
        raise RuntimeError('write to evaluator workspace was allowed')
print('isolated')
"""


def profile_config(workspace: Path, *, writable: bool) -> str:
    rules = {
        ":root": "deny", ":minimal": "read", ":tmpdir": "deny", ":slash_tmp": "deny",
        _PYTHON_ROOT: "read", str(workspace.resolve()): "write" if writable else "read",
    }
    filesystem = ",".join(f"{json.dumps(path, ensure_ascii=False)}={json.dumps(mode)}" for path, mode in rules.items())
    return f"permissions.{PROFILE}={{filesystem={{{filesystem}}},network={{enabled=false}}}}"


@dataclass(frozen=True)
class CommandResult:
    code: int
    stdout: bytes
    stderr: bytes


async def capture(
    argv: list[str], *, cwd: Path, env: dict[str, str], data: bytes = b"",
    timeout: float | None = WALL_SECONDS, output_limit: int = OUTPUT_BYTES,
) -> CommandResult:
    process = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, start_new_session=True, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None

    async def send() -> None:
        try:
            process.stdin.write(data)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()

    async def read(stream: asyncio.StreamReader) -> bytes:
        try:
            await stream.readexactly(output_limit + 1)
        except asyncio.IncompleteReadError as error:
            return error.partial
        raise ExperimentError(f"Command output exceeded {output_limit} bytes")

    tasks = (asyncio.create_task(send()), asyncio.create_task(read(process.stdout)),
             asyncio.create_task(read(process.stderr)), asyncio.create_task(process.wait()))
    try:
        _, stdout, stderr, code = await asyncio.wait_for(asyncio.gather(*tasks), timeout=timeout)
    except (TimeoutError, ExperimentError, asyncio.CancelledError):
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGINT)
        try:
            await asyncio.wait_for(process.wait(), timeout=1)
        except TimeoutError:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.wait_for(process.communicate(), timeout=2)
        raise
    return CommandResult(code, stdout, stderr)


class NativeRunner:
    def __init__(self) -> None:
        codex = shutil.which("codex")
        self.codex = str(Path(codex).resolve()) if codex else None
        self._ready = False

    async def _sandbox(self, workspace: Path, command: list[str], *, config: str,
                       data: bytes = b"", timeout: float = WALL_SECONDS) -> CommandResult:
        if self.codex is None:
            raise SandboxError("Install Codex CLI to use the macOS sandbox")
        env = {"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"}
        try:
            return await capture(
                [self.codex, "sandbox", "-P", PROFILE, "--include-managed-config", "-C", str(workspace),
                 "-c", config, "--", *command], cwd=workspace, env=env, data=data, timeout=timeout,
            )
        except TimeoutError:
            raise
        except OSError as error:
            raise SandboxError("Could not start Codex's macOS sandbox") from error

    async def verify_profile(self, workspace: Path, *, writable: bool, config: str) -> None:
        with TemporaryDirectory(prefix="eevee-outside-") as outside:
            sentinel = Path(outside) / "outside.txt"
            sentinel.write_text("unchanged", encoding="utf-8")
            marker = "write" if writable else "read"
            try:
                result = await self._sandbox(workspace, [PYTHON, "-I", "-B", "-c", _PROBE, str(sentinel), marker],
                                             config=config)
            except (TimeoutError, ExperimentError) as error:
                raise SandboxError("Could not verify the native permission profile") from error
            if result.code or result.stdout.strip() != b"isolated":
                raise SandboxError("Native isolation probe failed; use a host that allows Codex Seatbelt")
            if writable:
                (workspace / "inside.txt").unlink()

    async def prepare(self) -> dict[str, object]:
        self._ready = False
        if platform.system() != "Darwin" or self.codex is None:
            raise SandboxError("Final evaluation requires Codex CLI's local macOS sandbox")
        with TemporaryDirectory(prefix="eevee-measure-") as scratch:
            workspace = Path(scratch).resolve()
            await self.verify_profile(workspace, writable=False, config=profile_config(workspace, writable=False))
            version = await capture([self.codex, "--version"], cwd=workspace,
                                    env={"PATH": "/usr/bin:/bin"}, timeout=10)
        if version.code:
            raise SandboxError("Could not identify the Codex CLI version")
        self._ready = True
        return {
            "runtime": "codex-seatbelt-v1", "codex_version": version.stdout.decode().strip(),
            "python_version": platform.python_version(), "python_sha256": sha256(Path(PYTHON).read_bytes()).hexdigest(),
        }

    async def predict_project(self, workspace: Path, command: list[str], data: bytes, *, timeout: float) -> bytes:
        if not self._ready:
            raise SandboxError("Isolation must be verified before running a frozen candidate")
        if command[0] in {"python", "python3"}:
            command = [PYTHON, *command[1:]]
        result = await self._sandbox(workspace, command, config=profile_config(workspace, writable=False),
                                     data=data, timeout=timeout)
        if result.code:
            raise ExperimentError(f"Frozen predictor exited with code {result.code}.")
        return result.stdout
