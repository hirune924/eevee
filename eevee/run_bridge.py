"""MCP tools and session hooks for the native Eevee frontend."""

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Literal
from uuid import uuid4

import httpx
from mcp.server.fastmcp import Context, FastMCP
from mcp.shared.exceptions import McpError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, create_model

from .transport import INTERFACE_CHANNEL, local_paths, transport


STUDY_INSTRUCTIONS = (
    "Pass the user's whole research objective to the Coordinator. Present the initial experiment plan as a "
    "starting point. Carry over experiment limits and stopping criteria when the user sets them. "
    "Include a practical minimum improvement when specified by the user or the evaluation contract. "
    "Enable reuse_identical only when the development evaluator is documented as deterministic. "
    "Perform the attached Eevee study through its Coordinator and candidate workspaces. "
    "If an approval is unanswered, tell the user it is still pending and wait for the user's next turn."
)


class Evaluation(BaseModel):
    command: str
    mode: Literal["number", "exit_code"]
    direction: Literal["maximize", "minimize"] = "maximize"
    protected_paths: list[str] = Field(default_factory=list)
    timeout_seconds: float = Field(default=300, gt=0)
    metric: str | None = None
    split: str | None = None
    minimum_improvement: float | None = Field(default=None, ge=0, allow_inf_nan=False,
                                             description="Practical score difference for advisory stagnation detection.")
    reuse_identical: bool | None = Field(default=None, description="Reuse matching scores for deterministic evaluations.")


class ApprovalResponse(BaseModel):
    confirm: bool = Field(description="Check this box only if you approve the operation shown above.")


class RepeatableApprovalResponse(ApprovalResponse):
    remember: bool = Field(default=False, description="Also allow this exact request if it recurs in this study.")


class Connection:
    def __init__(self, socket, token):
        self.socket = str(socket)
        self.headers = {"Authorization": f"Bearer {token}"}

    async def call(self, endpoint, **body):
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=self.socket), base_url="http://eevee",
                                     headers=self.headers, timeout=30) as client:
            response = await client.post(endpoint, json=body)
            data = response.json()
            if not response.is_success:
                raise ValueError(data.get("error", f"Eevee returned HTTP {response.status_code}"))
            return data

    async def events(self, context_ref, after):
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=self.socket), base_url="http://eevee",
                                     headers=self.headers, timeout=20) as client:
            async with client.stream("GET", "/v1/events", params={"context_ref": context_ref},
                                     headers={"Last-Event-ID": str(after)}) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if line.startswith("data: "):
                        yield json.loads(line.removeprefix("data: "))


def operator_server(connection):
    namespace = uuid4().hex
    server = FastMCP("Eevee", instructions=(
        "Use Eevee's research tools for substantial experimental work the user requests. Use the context_ref "
        "from the Eevee session hook. After research_start, use research_watch to report progress and handle "
        "pending confirmations when the user wants you to stay with the work. Use research_review to show a "
        "pending request in the client's native dialog. Use normal tools for ordinary coding and questions. "
        + STUDY_INSTRUCTIONS
    ))

    async def call(ref, operation, **body):
        return await connection.call("/v1/interface", context_ref=ref, operation=operation, **body)

    @server.tool()
    async def research_start(context_ref: str, goal: str, ctx: Context, evaluation: Evaluation | None = None) -> dict:
        """Start the full study requested by the user. Include their scope and evaluation, plus starting ideas as suggestions."""
        return await call(context_ref, "start", command_id=f"{namespace}:{ctx.request_id}", goal=goal,
                          evaluation=evaluation.model_dump(exclude_none=True) if evaluation else None)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def research_status(context_ref: str, hypothesis_id: str | None = None) -> dict:
        """Read the study tree and observations, optionally focused on one hypothesis and its descendants."""
        return await call(context_ref, "status", hypothesis_id=hypothesis_id)

    @server.tool()
    async def research_freeze(context_ref: str, attempt_id: str | None = None) -> dict:
        """On the user's explicit request, freeze one development candidate for operator-side holdout scoring.

        The study ends its exploration at this point. Use attempt_id or the Coordinator's saved recommendation.
        """
        return await call(context_ref, "freeze", attempt_id=attempt_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def research_evidence(context_ref: str, hypothesis_id: str | None = None, mechanism: str | None = None,
                                outcome: Literal["measured", "unassessed", "failed", "regression"] | None = None,
                                before: str | None = None, limit: int = 20) -> dict:
        """Find saved evidence by branch, mechanism or outcome, including synthesis and stagnation history."""
        return await call(context_ref, "evidence", hypothesis_id=hypothesis_id, mechanism=mechanism,
                          outcome=outcome, before=before, limit=limit)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def research_diff(context_ref: str, attempt_id: str) -> dict:
        """Read the change from the study's original snapshot to the saved candidate."""
        return await call(context_ref, "diff", attempt_id=attempt_id)

    @server.tool()
    async def research_review(context_ref: str, request_id: str, ctx: Context) -> dict:
        """Open a native dialog for the specified pending operation or question."""
        state = await call(context_ref, "status")
        request = next((item for item in state["approvals"] if item["id"] == request_id), None)
        if request is None:
            raise ValueError("That request is not pending in this conversation's study.")
        message = (f"{request['client']} {request['role']} requests {request['operation']}\n\n"
                   f"{json.dumps(request['detail'], ensure_ascii=False, indent=2)}")
        questions = request["questions"]
        schema = RepeatableApprovalResponse if request.get("reusable") else ApprovalResponse
        if questions:
            native_questions = request["detail"].get("questions", [])
            fields = {f"answer_{i + 1}": (str, Field(description=(native_questions[i].get("question", key)
                                                                  if i < len(native_questions) else key)))
                      for i, key in enumerate(questions)}
            schema = create_model("ResearchAnswers", **fields)
        try:
            result = await ctx.elicit(message, schema)
        except (McpError, TimeoutError, ValueError):
            result = None
        if result is None or result.action == "cancel":
            state = await call(context_ref, "status")
            if not any(item["id"] == request_id for item in state["approvals"]):
                return {"status": "resolved", "request_id": request_id}
            return {"status": "pending", "request_id": request_id, "message": (
                "No decision was received. The native request is still pending. " + STUDY_INSTRUCTIONS
            )}
        action, answers = result.action, None
        remember = False
        if action == "accept":
            if questions:
                answers = {key: getattr(result.data, f"answer_{i + 1}") for i, key in enumerate(questions)}
                action = "answer"
            else:
                action = "approve" if result.data.confirm else "decline"
                remember = action == "approve" and getattr(result.data, "remember", False)
        return await call(context_ref, "answer", request_id=request_id, action=action, answers=answers,
                          remember=remember)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def research_watch(context_ref: str, ctx: Context, after: int = 0) -> dict:
        """Wait briefly for progress, an approval or a research result. Use the returned cursor on the next call."""
        state = await call(context_ref, "status")
        if not state["run"] or state["approvals"]:
            return state | {"cursor": after}
        cursor = after
        try:
            async with asyncio.timeout(16):
                async for event in connection.events(context_ref, after):
                    cursor = event["seq"]
                    kind = event["type"]
                    if kind == "session.progress":
                        await ctx.report_progress(cursor, message=f"{event['data']['role']}: {event['data']['item']}")
                    if kind in {"research.stagnation", "evaluation.duplicate"}:
                        state = await call(context_ref, "status")
                        return state | {"cursor": cursor, "event": event}
                    if kind.startswith(("approval.", "hypothesis.")) or kind in {"attempt.completed", "attempt.failed", "run.completed",
                                                                  "run.incomplete", "run.failed", "run.paused", "run.cancelled"}:
                        state = await call(context_ref, "status")
                        if state["approvals"] or kind != "approval.requested":
                            return state | {"cursor": cursor}
        except TimeoutError:
            pass
        return await call(context_ref, "status") | {"cursor": cursor}

    @server.tool()
    async def research_steer(context_ref: str, message: str) -> dict:
        """Record the user's requested change and deliver it to the running Coordinator when available."""
        return await call(context_ref, "steer", message=message)

    @server.tool()
    async def research_control(context_ref: str, action: Literal["pause", "resume", "cancel"]) -> dict:
        """Apply the user's explicit request to pause, resume or cancel the study in this conversation."""
        return await call(context_ref, "control", action=action)

    return server


def coordinator_server(connection):
    server = FastMCP("Eevee Coordinator")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def tree_read(hypothesis_id: str | None = None) -> dict:
        """Read hypotheses, prune reasons, aggregated evidence and experiments, optionally for a subtree."""
        return await connection.call("/v1/agent", operation="tree", hypothesis_id=hypothesis_id)

    @server.tool()
    async def hypothesis_propose(hypothesis: str, rationale: str, test: str,
                                 parent_id: str | None = None, based_on: list[str] | None = None,
                                 mechanism: str | None = None, failure_pattern: str | None = None,
                                 prediction: str | None = None, implementation_check: str | None = None,
                                 expected_cost: str | None = None, baseline_observation_id: str | None = None,
                                 conflicts_with: list[str] | None = None, mechanism_family: str | None = None) -> dict:
        """Register an untested idea. Use test for evidence of its effect and implementation_check for
        how to verify the mechanism is active. Cite the baseline and relevant or conflicting attempts.
        Set mechanism_family when naming a new direction underneath an existing branch; refinements inherit it."""
        return await connection.call("/v1/agent", operation="hypothesis_propose", hypothesis=hypothesis,
                                     rationale=rationale, test=test, parent_id=parent_id, based_on=based_on,
                                     mechanism=mechanism, failure_pattern=failure_pattern, prediction=prediction,
                                     implementation_check=implementation_check, expected_cost=expected_cost,
                                     baseline_observation_id=baseline_observation_id, conflicts_with=conflicts_with,
                                     mechanism_family=mechanism_family)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def hypothesis_compare(hypothesis_ids: list[str] | None = None, parent_id: str | None = None) -> dict:
        """Compare hypotheses with parent evidence and advisory overlap hints for the checks and mechanisms."""
        return await connection.call("/v1/agent", operation="hypothesis_compare", hypothesis_ids=hypothesis_ids,
                                     parent_id=parent_id)

    @server.tool()
    async def hypothesis_run(hypothesis_id: str, reason: str, goal: str | None = None,
                             from_attempt_id: str | None = None, based_on: list[str] | None = None,
                             compared_with: list[str] | None = None, purpose: str | None = None,
                             verification_evaluation: Evaluation | None = None) -> dict:
        """Run a registered hypothesis. Explain the choice and name compared hypotheses and supporting attempts.

        Eevee normally starts from the best measured candidate at the closest applicable ancestor (or this
        hypothesis if rerunning it). For a repair, pass the failed attempt as from_attempt_id on the same
        hypothesis, and describe the repair in purpose or goal. Use a new hypothesis for a different mechanism.
        With purpose=ablation, start from the scored unablated attempt and say which one component to remove.
        An optional verification_evaluation measures the unablated parent and the ablation under the same condition.
        """
        return await connection.call("/v1/agent", operation="hypothesis_run", hypothesis_id=hypothesis_id,
                                     reason=reason, goal=goal, from_attempt_id=from_attempt_id, based_on=based_on,
                                     compared_with=compared_with, purpose=purpose,
                                     verification_evaluation=verification_evaluation.model_dump(exclude_unset=True)
                                     if verification_evaluation else None)

    @server.tool()
    async def hypothesis_reproduce(attempt_id: str, reason: str, evaluation: Evaluation | None = None) -> dict:
        """Remeasure an immutable candidate without edits. A new development condition pairs it with the baseline."""
        return await connection.call("/v1/agent", operation="reproduce", attempt_id=attempt_id, reason=reason,
                                     evaluation=evaluation.model_dump(exclude_unset=True) if evaluation else None)

    @server.tool()
    async def hypothesis_summarize(hypothesis_id: str, summary: str, evidence: list[str],
                                   conditions: str | None = None, open_question: str | None = None) -> dict:
        """Save a synthesis for a hypothesis or the root using observed attempts from its subtree."""
        return await connection.call("/v1/agent", operation="hypothesis_summarize", hypothesis_id=hypothesis_id,
                                     summary=summary, evidence=evidence, conditions=conditions, open_question=open_question)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def hypothesis_evidence(hypothesis_id: str | None = None, mechanism: str | None = None,
                                  outcome: Literal["measured", "unassessed", "failed", "regression"] | None = None,
                                  before: str | None = None, limit: int = 20) -> dict:
        """Retrieve old observations and synthesis versions. Use the returned before ID for an older page."""
        return await connection.call("/v1/agent", operation="evidence", hypothesis_id=hypothesis_id,
                                     mechanism=mechanism, outcome=outcome, before=before, limit=limit)

    @server.tool()
    async def hypothesis_branch(hypothesis_id: str, action: Literal["prune", "reopen"], reason: str,
                                evidence: list[str] | None = None) -> dict:
        """Prune a subtree from future dispatch, or reopen it, with a recorded reason and optional evidence."""
        return await connection.call("/v1/agent", operation="hypothesis_branch", hypothesis_id=hypothesis_id,
                                     action=action, reason=reason, evidence=evidence)

    @server.tool()
    async def delegate(goal: str, reason: str, parent: str | None = None, based_on: list[str] | None = None,
                       purpose: str | None = None) -> dict:
        """Delegate an ad hoc experiment or a diagnostic. For registered hypotheses use hypothesis_run."""
        return await connection.call("/v1/agent", operation="delegate", goal=goal, reason=reason, parent=parent,
                                     based_on=based_on, purpose=purpose)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def attempt_wait(attempt_id: str) -> dict:
        """Wait briefly for the named Executor and return its observation or pending operator request."""
        return await connection.call("/v1/agent", operation="wait", attempt_id=attempt_id)

    @server.tool()
    async def finish_research(report: str, achieved: bool,
                              reason: Literal["goal_met", "scope_complete", "diminishing_returns", "blocked"],
                              evidence: list[str] | None = None, candidate_attempt_id: str | None = None) -> dict:
        """Propose a conclusion. Explain why remaining directions are out of scope, blocked or unlikely to help.

        Cite observed attempt IDs in evidence and distinguish a tested hypothesis from an unchanged code snapshot.
        Name the measured development candidate in candidate_attempt_id when recommending one.
        """
        return await connection.call("/v1/agent", operation="finish", report=report, achieved=achieved,
                                     reason=reason, evidence=evidence, candidate_attempt_id=candidate_attempt_id)

    return server


def bind_hook(provider):
    data = json.load(sys.stdin)
    socket, _ = local_paths(Path(data["cwd"]).resolve())
    channel = os.environ.get(INTERFACE_CHANNEL)
    with transport(socket) as client:
        try:
            response = client.post("/v1/bind", headers={"Authorization": f"Bearer {channel}"} if channel else {},
                                   json={key: data.get(key) for key in ("session_id", "cwd", "transcript_path",
                                                                       "permission_mode", "prompt")} | {"provider": provider},
                                   timeout=2)
            response.raise_for_status()
        except httpx.HTTPError:
            return
        binding = response.json()
    ref = binding["context_ref"]
    event = data["hook_event_name"]
    if event == "UserPromptSubmit":
        return
    context = (f"Eevee is connected to this conversation. For Eevee research tools use the latest context_ref {ref}. "
               + STUDY_INSTRUCTIONS)
    if binding["run_id"]:
        context += " This conversation already has a research run. Use research_status to inspect it."
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}))


def main():
    mode, *args = sys.argv[1:]
    if mode == "hook":
        bind_hook(*args)
        return
    path, token = args
    socket = Path(path)
    connection = Connection(socket, token)
    server = operator_server(connection) if mode == "interface" else coordinator_server(connection)
    server.run()


if __name__ == "__main__":
    main()
