"""Local HTTP service for native research sessions."""

import asyncio
import fcntl
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import token_urlsafe

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from .research.engine import ACTIVE, RunEngine
from .agents.permissions import interface_permissions, native_request
from .research.store import encode
from .research.tree import HYPOTHESIS_DETAILS, recovery_status


class Service:
    def __init__(self, engine):
        self.engine = engine
        self.channels = {}
        self.contexts = {}

    @staticmethod
    def token(request):
        return request.headers.get("Authorization", "").removeprefix("Bearer ")

    def context(self, request, ref):
        key = self.token(request)
        channel = self.channels.get(key)
        binding = self.contexts.get(ref)
        if channel is None or binding is None or binding["provider"] != channel["provider"] or (
                binding["channel"] is not None and binding["channel"] != key):
            raise ValueError("This session is not connected. Reopen it through eevee run to reconnect.")
        binding["channel"] = key
        conversation = binding["session_id"]
        return channel, conversation, self.engine.store.current(channel["provider"], conversation)

    async def health(self, _request):
        return JSONResponse({"ok": True})

    async def channel(self, request):
        body = await request.json()
        if body["provider"] not in {"codex", "claude"}:
            raise ValueError("Choose Codex or Claude Code.")
        key = token_urlsafe(32)
        self.channels[key] = {"provider": body["provider"], "model": body.get("model"), "refs": {}}
        return JSONResponse({"channel": key})

    async def bind(self, request):
        body = await request.json()
        key = self.token(request)
        channel = self.channels.get(key)
        provider = channel["provider"] if channel else body.get("provider")
        if provider not in {"codex", "claude"}:
            raise ValueError("Unknown Eevee provider.")
        conversation = body["session_id"]
        if not isinstance(conversation, str) or not conversation.strip():
            raise ValueError("The native client did not supply a session ID.")
        if Path(body["cwd"]).resolve() != self.engine.project:
            raise ValueError("The native session is in a different project.")
        ref = channel["refs"].setdefault(conversation, token_urlsafe(24)) if channel else token_urlsafe(24)
        binding = {"provider": provider, "session_id": conversation, "channel": key if channel else None}
        if channel:
            binding.update(permission_mode=body.get("permission_mode"), transcript_path=body.get("transcript_path"))
            binding["prompt"] = body.get("prompt") or self.contexts.get(ref, {}).get("prompt")
        self.contexts[ref] = binding
        run_id = self.engine.store.current(provider, conversation)
        return JSONResponse({"context_ref": ref, "run_id": run_id})

    async def interface(self, request):
        body = await request.json()
        channel, conversation, run_id = self.context(request, body["context_ref"])
        action = body["operation"]
        if action == "start":
            binding = self.contexts[body["context_ref"]]
            permissions = interface_permissions(channel["provider"], binding, self.engine.project)
            run = self.engine.start(channel["provider"], conversation, body["command_id"], body["goal"],
                                    channel["model"], body.get("evaluation"), permissions,
                                    user_request=native_request(channel["provider"], binding))
            return JSONResponse(run, status_code=202)
        if action == "status":
            state = self.engine.state(run_id, body.get("hypothesis_id"))
            final = self.engine.store.get("final", run_id) if run_id else None
            return JSONResponse(state | {"final_evaluation": final})
        if run_id is None:
            raise ValueError("This conversation has no research run.")
        if action == "freeze":
            return JSONResponse(self.engine.freeze(run_id, body.get("attempt_id")))
        if action == "evidence":
            return self.evidence(run_id, body)
        if action == "answer":
            return JSONResponse(self.engine.answer(run_id, body["request_id"], body["action"], body.get("answers"),
                                                   remember=body.get("remember") is True))
        if action == "control":
            permissions = None
            if body["action"] == "resume":
                permissions = interface_permissions(channel["provider"], self.contexts[body["context_ref"]],
                                                    self.engine.project)
            return JSONResponse(await self.engine.control(run_id, body["action"], permissions=permissions))
        if action == "diff":
            attempt = self.engine.lookup("attempt", body["attempt_id"])
            if attempt["run_id"] != run_id or not attempt.get("artifact"):
                raise ValueError("That attempt has no saved candidate in this study.")
            baseline = self.engine.lookup("run", run_id)["baseline"]
            diff = await asyncio.to_thread(self.engine.artifacts.diff, baseline, attempt["artifact"])
            return JSONResponse({"attempt_id": attempt["id"], "artifact": attempt["artifact"], "diff": diff})
        if action == "steer":
            note = body["message"].strip()
            if not note:
                raise ValueError("Describe the change in direction.")
            run = self.engine.lookup("run", run_id)
            self.engine.put("run", run | {"notes": [*run["notes"], note]}, "user.direction_recorded")
            if session := self.engine.live.get(run_id):
                try:
                    await asyncio.wait_for(session.steer(note), 5)
                except (RuntimeError, TimeoutError):
                    pass
                else:
                    return JSONResponse({"status": "delivered"})
            return JSONResponse({"status": "saved"})
        raise ValueError("Unknown research operation.")

    async def events(self, request):
        _, _, run_id = self.context(request, request.query_params["context_ref"])
        if run_id is None:
            raise ValueError("This conversation has no research run.")
        cursor = int(request.headers.get("Last-Event-ID", "0"))

        async def stream():
            nonlocal cursor
            while True:
                wake = self.engine.changed
                events = self.engine.store.events(run_id, cursor)
                for event in events:
                    cursor = event["seq"]
                    yield f"id: {cursor}\ndata: {encode(event)}\n\n"
                if events:
                    continue
                if self.engine.lookup("run", run_id)["status"] not in ACTIVE:
                    return
                try:
                    await asyncio.wait_for(wake.wait(), 8)
                except TimeoutError:
                    yield ": keepalive\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    async def agent(self, request):
        run_id = self.engine.agents.get(self.token(request))
        if run_id is None:
            raise ValueError("Unknown Eevee agent session.")
        body = await request.json()
        action = body["operation"]
        if action == "tree":
            return JSONResponse(self.engine.state(run_id, body.get("hypothesis_id")))
        if action == "evidence":
            return self.evidence(run_id, body)
        if action == "hypothesis_propose":
            details = {key: body.get(key) for key in HYPOTHESIS_DETAILS}
            return JSONResponse(self.engine.propose_hypothesis(
                run_id, body["hypothesis"], body["rationale"], body["test"], body.get("parent_id"), body.get("based_on"),
                details=details, baseline_observation_id=body.get("baseline_observation_id"),
                conflicts_with=body.get("conflicts_with"),
            ))
        if action == "hypothesis_compare":
            return JSONResponse(self.engine.compare_hypotheses(run_id, body.get("hypothesis_ids"), body.get("parent_id")))
        if action == "hypothesis_run":
            return JSONResponse(self.engine.run_hypothesis(run_id, body["hypothesis_id"], body["reason"],
                                                           goal=body.get("goal"), from_attempt_id=body.get("from_attempt_id"),
                                                           based_on=body.get("based_on"), compared_with=body.get("compared_with"),
                                                           purpose=body.get("purpose"),
                                                           verification_evaluation=body.get("verification_evaluation")))
        if action == "reproduce":
            return JSONResponse(self.engine.reproduce(run_id, body["attempt_id"], body["reason"], body.get("evaluation")))
        if action == "hypothesis_summarize":
            return JSONResponse(self.engine.summarize_hypothesis(run_id, body["hypothesis_id"], body["summary"],
                                body["evidence"], conditions=body.get("conditions"), open_question=body.get("open_question")))
        if action == "hypothesis_branch":
            return JSONResponse(self.engine.edit_branch(run_id, body["hypothesis_id"], body["action"], body["reason"],
                                                        body.get("evidence")))
        if action == "delegate":
            return JSONResponse(self.engine.delegate(run_id, body["goal"], body.get("parent"), body["reason"],
                                                     body.get("based_on"), purpose=body.get("purpose")))
        if action == "wait":
            key = body["attempt_id"]
            attempt = self.engine.lookup("attempt", key)
            if attempt["run_id"] != run_id:
                raise ValueError("That experiment belongs to another study.")
            deadline = time.monotonic() + 12
            while key in self.engine.workers and time.monotonic() < deadline:
                state = self.engine.state(run_id)
                if state["approvals"]:
                    return JSONResponse(state)
                wake = self.engine.changed
                try:
                    await asyncio.wait_for(wake.wait(), max(0, deadline - time.monotonic()))
                except TimeoutError:
                    break
            attempt = self.engine.lookup("attempt", key)
            study = self.engine.lookup("run", run_id)
            return JSONResponse(attempt | {"recovery": recovery_status(attempt),
                                           "stagnation": self.engine.record_stagnation(study)})
        if action == "finish":
            return JSONResponse(self.engine.propose_conclusion(
                run_id, body["report"], body["achieved"], body["reason"], body.get("evidence"),
                candidate_attempt_id=body.get("candidate_attempt_id"),
            ))
        raise ValueError("Unknown Coordinator operation.")

    def evidence(self, run_id, body):
        return JSONResponse(self.engine.search_evidence(run_id, body.get("hypothesis_id"), body.get("mechanism"),
                            body.get("outcome"), body.get("before"), body.get("limit", 20)))

    def app(self):
        @asynccontextmanager
        async def lifespan(_app):
            yield
            await self.engine.close()

        async def bad_request(_request, error):
            return JSONResponse({"error": str(error)}, status_code=400)

        return Starlette(lifespan=lifespan, routes=[
            Route("/health", self.health), Route("/v1/channels", self.channel, methods=["POST"]),
            Route("/v1/bind", self.bind, methods=["POST"]), Route("/v1/interface", self.interface, methods=["POST"]),
            Route("/v1/events", self.events), Route("/v1/agent", self.agent, methods=["POST"]),
        ], exception_handlers={ValueError: bad_request, KeyError: bad_request})


def main():
    project, socket, directory = map(Path, sys.argv[1:])
    os.umask(0o077)
    with (directory / "service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        socket.unlink(missing_ok=True)
        try:
            uvicorn.run(Service(RunEngine(project, directory, socket)).app(), uds=str(socket),
                        access_log=False, log_level="warning", timeout_graceful_shutdown=10)
        finally:
            socket.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
