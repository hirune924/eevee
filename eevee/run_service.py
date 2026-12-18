"""Local HTTP service for native research sessions."""

import asyncio
import fcntl
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import token_urlsafe

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from .research.engine import ACTIVE, RunEngine, explicit_condition
from .research.compute import validate_slots
from .research import executor_feed, interaction
from .agents.permissions import interface_permissions, native_request
from .evaluation.development import DEFAULT_RUNNER, stored_runner, validate_runner
from .language import DEFAULT_LANGUAGE, study_language, validate_language
from .research.routing import secondary_config
from .research.context import present
from .research.briefs import related_entry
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
        return JSONResponse({"ok": True, "research_modes": True})

    async def channel(self, request):
        body = await request.json()
        if body["provider"] not in {"codex", "claude"}:
            raise ValueError("Choose Codex or Claude Code.")
        secondary = secondary_config(body["provider"], body.get("secondary"))
        language = validate_language(body.get("language", DEFAULT_LANGUAGE))
        evaluation_runner = validate_runner(body.get("evaluation_runner", DEFAULT_RUNNER))
        slots = validate_slots(body.get("compute_slots"))
        key = token_urlsafe(32)
        self.channels[key] = {"provider": body["provider"], "model": body.get("model"),
                              "language": language, "max_attempts": body.get("max_attempts"),
                              "evaluation_runner": evaluation_runner,
                              "web_search": body.get("web_search"), "refs": {}}
        result = {"channel": key, "language": language, "evaluation_runner": evaluation_runner}
        if slots is not None:
            self.channels[key]["compute_slots"] = result["compute_slots"] = slots
        if secondary:
            self.channels[key]["secondary"] = secondary
            result["secondary"] = secondary
            if secondary["provider"] == "claude":
                result["secondary_permission_mode"] = secondary.get("permission_mode", "follow_reviewer")
        return JSONResponse(result)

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
            binding["web_search"] = channel["web_search"]
            binding.update(permission_mode=body.get("permission_mode"), transcript_path=body.get("transcript_path"))
            binding["prompt"] = body.get("prompt") or self.contexts.get(ref, {}).get("prompt")
        self.contexts[ref] = binding
        run_id = self.engine.store.current(provider, conversation)
        result = {"context_ref": ref, "run_id": run_id}
        if channel:
            result["language"] = channel["language"]
            result["evaluation_runner"] = channel["evaluation_runner"]
        if run_id:
            run = self.engine.lookup("run", run_id)
            result["language"] = study_language(run)
            if run.get("evaluation"):
                result["study_evaluation_runner"] = stored_runner(run["evaluation"])
            cfg = interaction.state(run)
            result["research_mode"] = cfg["mode"]
            result["review_pending"] = bool(interaction.waiting(run) or cfg.get("questions"))
        if channel and channel.get("secondary"):
            result["secondary"] = channel["secondary"]
        return JSONResponse(result)

    async def interface(self, request):
        body = await request.json()
        channel, conversation, run_id = self.context(request, body["context_ref"])
        action = body["operation"]

        if action == "start":
            binding = self.contexts[body["context_ref"]]
            permissions = interface_permissions(channel["provider"], binding, self.engine.project)
            run = self.engine.start(channel["provider"], conversation, body["command_id"], body["goal"],
                                    channel["model"], body.get("evaluation"), permissions,
                                    user_request=native_request(channel["provider"], binding),
                                    language=channel["language"],
                                    evaluation_runner=channel["evaluation_runner"],
                                    compute_slots=channel.get("compute_slots"),
                                    secondary=channel.get("secondary"),
                                    interaction_config=interaction.requested(body),
                                    max_attempts=channel.get("max_attempts"),
                                    completion_condition=body.get("completion_condition"))
            return JSONResponse(run, status_code=202)
        if action == "status":
            state = self.engine.state(run_id, body.get("hypothesis_id"), detail=body.get("detail", False))
            if run_id and body.get("detail"):
                state["consultations"] = self.engine.store.list("consultation", run_id)
            final = self.engine.store.get("final", run_id) if run_id else None
            return JSONResponse(state | {"final_evaluation": final})
        if run_id is None:
            raise ValueError("This conversation has no research run.")
        if action == "mode":
            if "mode" not in body:
                raise ValueError("Specify the requested research mode.")
            run = self.engine.lookup("run", run_id)
            config = interaction.requested(body, interaction.state(run))
            result = await self.engine.steer(run, (body.get("message") or "").strip(), config=config,
                                             reply_to=body.get("reply_to"), audience=body.get("audience", "all"))
            return JSONResponse(result | {"interaction": interaction.state(self.engine.lookup("run", run_id))})
        if action == "consultation":
            review = self.engine.lookup("consultation", body["review_id"])
            if review["run_id"] != run_id:
                raise ValueError("This consultation belongs to another study.")
            return JSONResponse(review)
        if action == "freeze":
            return JSONResponse(self.engine.freeze(run_id, body.get("attempt_id")))
        if action == "evidence":
            return JSONResponse(self.evidence(run_id, body))
        if action == "answer":
            return JSONResponse(self.engine.answer(run_id, body["request_id"], body["action"], body.get("answers"),
                                                   remember=body.get("remember") is True))
        if action == "control":
            permissions = None
            if body["action"] == "resume":
                permissions = interface_permissions(channel["provider"], self.contexts[body["context_ref"]],
                                                    self.engine.project)
            return JSONResponse(await self.engine.control(run_id, body["action"], permissions=permissions,
                                                          compute_slots=channel.get("compute_slots"),
                                                          secondary_mode=channel.get("secondary", {}).get("permission_mode"),
                                                          model=channel.get("model")))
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
            if (condition := body.get("completion_condition")) is not None:
                binding = self.contexts[body["context_ref"]]
                run["completion_condition"] = (explicit_condition(condition, native_request(channel["provider"], binding))
                                               if condition else None)
            return JSONResponse(await self.engine.steer(run, note, reply_to=body.get("reply_to"),
                                                        audience=body.get("audience", "all")))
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
        token = self.token(request)
        body = await request.json()
        reader = token in self.engine.readers
        run_id, own_id = self.engine.readers[token] if reader else (self.engine.agents.get(token), None)
        if run_id is None:
            raise ValueError("Unknown Eevee agent session.")
        action = body["operation"]
        feed = self.engine.executor_feeds.get(own_id) if reader else None

        def respond(data):
            if feed:
                data = executor_feed.attach_pending(self.engine.store, feed, data)
            return JSONResponse(data)

        if action == "directions_ack" and feed:
            result = executor_feed.acknowledge(self.engine.store, feed, body["revisions"])
            self.engine.wake()
            return respond(result)
        if action == "tree":
            state = self.engine.agent_view(run_id, body.get("hypothesis_id"), view=body.get("view", "overview"),
                                           detail=body.get("detail", False), offset=body.get("offset", 0),
                                           revision=body.get("revision"))
            if reader:
                state.pop("approvals", None)
                if "run" in state and not body.get("detail"):
                    state = executor_feed.reference_scope(state)
                if feed and ("run" in state or body.get("view") == "directions"):
                    feed.scope(self.engine.lookup("run", run_id), state)
            return respond(state)
        if action == "evidence":
            if reader and body.get("attempt_id") and not (body.get("detail") or body.get("include_history")):
                attempt = self.engine.attempt_detail(run_id, body["attempt_id"])
                return respond({"attempt": executor_feed.evidence_view(attempt),
                                "more": "Use detail=true for original context and full history."})
            return respond(self.evidence(run_id, body, brief=not body.get("detail")))
        if action == "compute_slot" and reader:
            pool = self.engine.compute_pool(self.engine.running_study(run_id))
            operation = body.get("action")
            if operation == "acquire":
                await pool.acquire(own_id, timeout=12)
            elif operation == "release":
                pool.release(own_id)
            elif operation != "status":
                raise ValueError("Choose acquire, release or status.")
            state = pool.state()
            return respond({"granted": pool.slots is None or own_id in state["holding"],
                            "queued": own_id in state["waiting"], **state})
        if action == "experiment_plans":
            subject = body.get("attempt_id") or own_id
            known = body.get("known_revisions")
            if known is not None and (not isinstance(known, dict) or
                                      any(type(v) is not int or v < 0 for v in known.values())):
                raise ValueError("Use a map of attempt IDs to known plan revisions.")
            data = self.engine.experiment_plans(run_id, subject, include_history=body.get("include_history", False),
                                                offset=body.get("offset", 0))
            if feed and subject == own_id:
                data = feed.board(data, detail=body.get("detail") or body.get("include_history"),
                                  known_revisions=known)
            return respond(data)
        if action == "experiment_plan" and reader:
            if body.get("attempt_id", own_id) != own_id or body.get("run_id", run_id) != run_id:
                raise ValueError("Publish only your own experiment plan.")
            data = self.engine.publish_plan(run_id, own_id, body["intent"], body.get("previous_revision", 0))
            return respond(feed.board(data, detail=body.get("detail")) if feed else data)
        if reader:
            raise ValueError("Use the Coordinator session to update this study.")
        if action == "consult_user":
            review = self.engine.consult(
                run_id, kind=body["kind"], revision=body["revision"], summary=body["summary"],
                recommendation=body.get("recommendation"), options=body.get("options"),
                question=body.get("question"), evidence=body.get("evidence"), hypothesis_id=body.get("hypothesis_id"))
            return JSONResponse(present(review, "id", "kind", "status"))
        if action == "directions_update":
            return JSONResponse(self.engine.directions_update(
                run_id, body["previous"], body["through"], body["retire"], body["reason"], body.get("restore", []),
                body.get("policy")))
        if action == "strategy_update":
            saved = self.engine.strategy_update(run_id, body["change"])
            return JSONResponse(present(saved, "id", "change_id", "previous", "evidence_through", "page_refs", "decision_refs"))

        def receipt(attempt):
            return JSONResponse(present(attempt, "id", "status", "hypothesis_id", "direction_id", "parent", "based_on",
                                        "provider", "model", "requested_model", "routing_reason",
                                        "decision_id", "decision_version", "strategy_version", "request_id", "title",
                                        "deliverable", "workload") | {"more": "hypothesis_evidence(attempt_id=...) for full assignment"})

        assignment = {key: body.get(key) for key in ("decision_id", "request_id", "decision_version", "direction_id",
                                                       "alternative", "reconsider_when", "citations")}
        if action == "hypothesis_propose":
            details = {key: body.get(key) for key in HYPOTHESIS_DETAILS}
            return JSONResponse(self.engine.propose_hypothesis(
                run_id, body["hypothesis"], body["rationale"], body["test"], body.get("parent_id"), body.get("based_on"),
                details=details, baseline_observation_id=body.get("baseline_observation_id"),
                conflicts_with=body.get("conflicts_with"), direction_id=body.get("direction_id"),
            ))
        if action == "hypothesis_compare":
            comparison = self.engine.compare_hypotheses(run_id, body.get("hypothesis_ids"), body.get("parent_id"),
                                                        estimates=body.get("estimates"), offset=body.get("offset", 0),
                                                        detail=body.get("detail", False))
            return JSONResponse(comparison)
        if action == "hypothesis_run":
            return receipt(self.engine.run_hypothesis(run_id, body["hypothesis_id"], body.get("reason"),
                                                           independent=body.get("independent"),
                                                           workload=body.get("workload"),
                                                           deliverable=body.get("deliverable"), **assignment,
                                                           goal=body.get("goal"), from_attempt_id=body.get("from_attempt_id"),
                                                           based_on=body.get("based_on"), compared_with=body.get("compared_with"),
                                                           purpose=body.get("purpose"), title=body.get("title"),
                                                           from_baseline=body.get("from_baseline", False),
                                                           screening_plan=body.get("screening_plan"),
                                                           verification_evaluation=body.get("verification_evaluation")))
        if action == "reproduce":
            return receipt(self.engine.reproduce(run_id, body["attempt_id"], body.get("reason"), body.get("evaluation"),
                                                      **assignment))
        if action == "hypothesis_summarize":
            node = self.engine.summarize_hypothesis(run_id, body["hypothesis_id"], body["summary"],
                                body["evidence"], conditions=body.get("conditions"), open_question=body.get("open_question"))
            return JSONResponse({k: v for k, v in node.items() if k != "synthesis_history"})
        if action == "hypothesis_branch":
            return JSONResponse(self.engine.edit_branch(run_id, body["hypothesis_id"], body["action"], body["reason"],
                                                        body.get("evidence")))
        if action == "delegate":
            return receipt(self.engine.delegate(run_id, body["goal"], body.get("parent"), body.get("reason"),
                                                     independent=body.get("independent"),
                                                     based_on=body.get("based_on"), purpose=body.get("purpose"), title=body.get("title"),
                                                     workload=body.get("workload"),
                                                     deliverable=body.get("deliverable"), **assignment))
        if action == "wait":
            key = body["attempt_id"]
            attempt = self.engine.lookup("attempt", key)
            if attempt["run_id"] != run_id:
                raise ValueError("That experiment belongs to another study.")
            deadline = time.monotonic() + 12
            while key in self.engine.workers and time.monotonic() < deadline:
                approvals = [a for a in self.engine.store.list("approval", run_id) if a["status"] == "pending"]
                if approvals:
                    return JSONResponse({"id": key, "status": self.engine.lookup("attempt", key)["status"],
                                         "approvals": approvals})
                wake = self.engine.changed
                try:
                    await asyncio.wait_for(wake.wait(), max(0, deadline - time.monotonic()))
                except TimeoutError:
                    break
            if key in self.engine.workers and not body.get("detail"):
                return receipt(self.engine.lookup("attempt", key))
            attempt = self.engine.attempt_detail(run_id, key)
            study = self.engine.lookup("run", run_id)
            if not body.get("detail"):
                attempt = {k: v for k, v in attempt.items() if k not in
                           ("context", "plan_history", "review_history", "observation_history", "decision", "request_signature")}
                if attempt.get("report_sections"):
                    attempt.pop("report", None)
                attempt["more"] = "hypothesis_evidence(attempt_id=...) for full report, history and context."
            return JSONResponse(attempt | {"recovery": recovery_status(attempt),
                                           "stagnation": self.engine.record_stagnation(study)})
        if action == "finish":
            return JSONResponse(self.engine.propose_conclusion(
                run_id, body["report"], body["achieved"], body["reason"], body.get("evidence"),
                candidate_attempt_id=body.get("candidate_attempt_id"),
            ))
        if action == "review_attempt":
            return JSONResponse(self.engine.review_attempt(run_id, body["attempt_id"], body["finding"],
                                                           body.get("doubt"), body.get("next_action")))
        raise ValueError("Unknown Coordinator operation.")

    def evidence(self, run_id, body, *, brief=False):
        if attempt_id := body.get("attempt_id"):
            return {"attempt": self.engine.attempt_detail(run_id, attempt_id)}
        result = self.engine.search_evidence(run_id, body.get("hypothesis_id"), body.get("mechanism"),
                                             body.get("outcome"), body.get("before"), body.get("limit", 20))
        if brief:
            result["observations"] = [related_entry(item) for item in result["observations"]]
            result["more"] = "Follow before for older findings. Use attempt_id for the original trial or detail=true for all observation fields."
        if not body.get("include_history"):
            result["synthesis_history"] = result["synthesis_history"][-1:]
            result["stagnation_history"] = result["stagnation_history"][-1:]
        return result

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
