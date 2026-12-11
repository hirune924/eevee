"""A stdio connection to the installed Codex App Server."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager, suppress


class CodexRPC:
    def __init__(self, process, on_request):
        self.process = process
        self.on_request = on_request
        self.notifications = asyncio.Queue()
        self.pending = {}
        self.server_requests = {}
        self.sequence = 0

    @staticmethod
    @asynccontextmanager
    async def connect(cli, config, cwd, env, on_request):
        argv = [cli]
        for setting in config:
            argv.extend(["--config", setting])
        argv.extend(["app-server", "--listen", "stdio://"])
        process = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env={**os.environ, **env},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024,
        )
        rpc = CodexRPC(process, on_request)
        reader = asyncio.create_task(rpc.read())
        try:
            await asyncio.wait_for(rpc.call("initialize", {
                "clientInfo": {"name": "eevee", "title": "Eevee", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True, "mcpServerOpenaiFormElicitation": True},
            }), 30)
            await rpc.send({"method": "initialized"})
            yield rpc
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 3)
                except asyncio.TimeoutError:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            requests = list(rpc.server_requests.values())
            for request in requests:
                request.cancel()
            await asyncio.gather(*requests, return_exceptions=True)

    async def send(self, payload):
        self.process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
        await self.process.stdin.drain()

    async def call(self, method, params):
        self.sequence += 1
        request_id = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self.send({"id": request_id, "method": method, "params": params})
            return await future
        finally:
            self.pending.pop(request_id, None)

    async def answer(self, message):
        try:
            result = await self.on_request(message["method"], message.get("params", {}))
        except Exception as error:
            response = {"error": {"code": -32603, "message": str(error)}}
        else:
            response = {"result": result}
        with suppress(ConnectionError):
            await self.send({"id": message["id"], **response})

    async def read(self):
        error = "Codex App Server closed its output"
        try:
            async for line in self.process.stdout:
                message = json.loads(line)
                request_id = message.get("id")
                method = message.get("method")
                if method and request_id is not None:
                    task = asyncio.create_task(self.answer(message))
                    self.server_requests[request_id] = task
                    task.add_done_callback(lambda done, key=request_id: self.server_requests.pop(key, None))
                elif method:
                    params = message.get("params", {})
                    if method == "serverRequest/resolved":
                        if task := self.server_requests.pop(params.get("requestId"), None):
                            task.cancel()
                    self.notifications.put_nowait((method, params))
                elif (future := self.pending.get(request_id)) and not future.done():
                    if failure := message.get("error"):
                        future.set_exception(RuntimeError(failure.get("message", "Codex RPC error")))
                    else:
                        future.set_result(message.get("result"))
        except (ValueError, OSError) as exc:
            error = str(exc)
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError(error))
            self.notifications.put_nowait(("eevee/disconnected", {"message": error}))
