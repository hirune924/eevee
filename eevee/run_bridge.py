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

from .language import DEFAULT_LANGUAGE, LANGUAGES, study_language
from .research.compute import Workload
from .research.selection import HypothesisEstimate
from .research.plans import ExperimentPlan
from .research.evidence import Citation
from .research.interaction import Kind, Mode, waiting
from .research.strategy import Deliverable, StrategyChange
from .transport import INTERFACE_CHANNEL, local_paths, transport


Audience = Literal["all", "future", "coordinator"] | list[str]


STUDY_INSTRUCTIONS = (
    "For new studies default to plan, discuss the map with the user, then on their go-ahead enter interactive. "
    "Use auto from the start for autonomous, unattended or benchmark runs. Follow explicit preferences. "
    "Use research_mode in the same study whenever the user changes collaboration style. Never restart to switch. "
    "A requested review interval is not a trial limit. Set wait_for_review only if explicitly asked to wait. "
    "During planning follow research_watch until a plan arrives. In interactive mode watch for consultations "
    "while monitoring. On reconnect check run.interaction.latest and questions via research_status. "
    "Present the summary, alternatives, recommendation and question in the study's response language. "
    "A waiting review needs a user response. For plan revisions or answers call research_steer with reply_to. "
    "For plan approval call research_mode with reply_to and the desired mode. Never approve on the user's behalf. "
    "Advisory reviews continue independently. Keep the user's answer distinct from permission approvals. "
    "Pass the user's whole research objective to the Coordinator. Present the initial experiment plan as a "
    "starting point. Carry over experiment limits and stopping criteria when the user sets them. "
    "Leave methods, source research, web search, dependencies, candidate files, compute and time open unless "
    "the user or the actual task requires a constraint. Do not import restrictions from earlier benchmarks. "
    "Separate scoring integrity and held-out answers from research into public methods. Preserve native permissions. "
    "Use only trusted development evaluation commands consistent with the user's instructions. "
    "Protect the evaluator and its inputs, not the candidate's implementation or dependency manifests by default. "
    "Pass completion_condition only for a concrete endpoint the user requested, quoting their exact words. "
    "An open-ended objective like improving a model has no completion condition. Report progress while it runs; "
    "use research_control to pause or cancel at the user's request. "
    "Relay study-wide changes promptly to all Executors via research_steer. For a narrower change use "
    "audience='future', 'coordinator' or specific attempt IDs as requested. Distinguish finishing in-flight work "
    "from interrupting it. Check executor_deliveries in research_status for important instructions. Only "
    "confirmed indicates an Executor acknowledged receipt. Report pending or missed recipients accurately. "
    "Use research_steer only for changes the user directs at the study. Leave experiment choices to the "
    "Coordinator when monitoring or evaluating autonomous research. Feedback about Eevee itself is a development "
    "request unless the user also asks to intervene in a study. "
    "When there is no meaningful aggregate score, preserve the user's criteria. Use observations mode for "
    "a JSON evaluator that reports named metrics, checks or a summary, exit_code for a pass/fail command, "
    "or omit evaluation and have the Executor gather and report findings. "
    "Include a practical minimum improvement when specified by the user or the evaluation contract. "
    "Enable reuse_identical only when the development evaluator is documented as deterministic. "
    "Perform the attached Eevee study through its Coordinator and candidate workspaces. "
    "If an approval is unanswered, tell the user it is still pending. Do not assume a dialog was displayed. "
    "Wait for the user's next turn."
)


class Evaluation(BaseModel):
    command: str
    mode: Literal["number", "exit_code", "observations"] = Field(
        description="Numeric score, command pass/fail, or a JSON object with metrics, checks, or summary without a score.")
    direction: Literal["maximize", "minimize"] = "maximize"
    protected_paths: list[str] = Field(default_factory=list)
    timeout_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False,
        description="Optional per-evaluation deadline when requested or required by the task.")
    metric: str | None = None
    split: str | None = None
    minimum_improvement: float | None = Field(default=None, ge=0, allow_inf_nan=False,
                                             description="Practical score difference for advisory stagnation detection.")
    reuse_identical: bool | None = Field(default=None, description="Reuse matching results for deterministic evaluations.")


class ElicitationForm(BaseModel):
    @classmethod
    def model_json_schema(cls, **kwargs):
        # Codex rejects unknown keys on the enclosing MCP form, including Pydantic's
        # model title. Field titles are valid and useful in the native dialog.
        schema = super().model_json_schema(**kwargs)
        schema.pop("title", None)
        return schema


class ApprovalResponse(ElicitationForm):
    confirm: bool = Field(description="Check this box only if you approve the operation shown above.")


class RepeatableApprovalResponse(ApprovalResponse):
    remember: bool = Field(default=False, description="Also allow this exact request if it recurs in this study.")


class JapaneseApprovalResponse(ApprovalResponse):
    confirm: bool = Field(description="上記の操作を許可する場合のみチェックしてください。")


class JapaneseRepeatableApprovalResponse(JapaneseApprovalResponse):
    remember: bool = Field(default=False, description="この研究で同一の要求があったときも許可します。")


class Connection:
    def __init__(self, socket, token):
        self.socket = str(socket)
        self.headers = {"Authorization": f"Bearer {token}"}

    async def call(self, endpoint, **body):
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=self.socket), base_url="http://eevee",
                                     headers=self.headers, timeout=30) as client:
            if endpoint == "/v1/interface" and body.get("operation") == "start" and body.get("mode") != "auto":
                # Older services silently ignore mode and would launch experiments before plan approval.
                if not (await client.get("/health")).json().get("research_modes"):
                    raise ValueError("This Eevee service predates research modes. Restart it after active work finishes.")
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
    async def research_start(context_ref: str, goal: str, ctx: Context, evaluation: Evaluation | None = None,
                             completion_condition: str | None = None, mode: Mode = "plan",
                             every_attempts: int | None = None, every_minutes: float | None = None,
                             wait_for_review: bool = False) -> dict:
        """Start a study with the user's scope and evaluation. Plan discusses the map before experiments,
        interactive proceeds while consulting, auto runs autonomously. Review intervals are optional."""
        return await call(context_ref, "start", command_id=f"{namespace}:{ctx.request_id}", goal=goal,
                          evaluation=evaluation.model_dump(exclude_none=True) if evaluation else None,
                          completion_condition=completion_condition, mode=mode, every_attempts=every_attempts,
                          every_minutes=every_minutes, wait_for_review=wait_for_review)

    @server.tool()
    async def research_mode(context_ref: str, mode: Mode, every_attempts: int | None = None,
                            every_minutes: float | None = None, wait_for_review: bool | None = None,
                            message: str | None = None, reply_to: str | None = None, audience: Audience = "all") -> dict:
        """Change the current study's mode on the user's request. Plan holds new experiments for discussion.
        Interactive continues by default and consults at major decisions or user-specified intervals. Set
        wait_for_review only on explicit request. Auto clears review schedules. Give reply_to for plan approval
        and message for any additional directions. Leaving plan for interactive inherits its review schedule."""
        return await call(context_ref, "mode", mode=mode, every_attempts=every_attempts,
                          every_minutes=every_minutes, wait_for_review=wait_for_review,
                          message=message, reply_to=reply_to, audience=audience)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def research_status(context_ref: str, hypothesis_id: str | None = None, detail: bool = False) -> dict:
        """Read the study overview or a subtree. Use detail for full records, research_evidence for one attempt."""
        return await call(context_ref, "status", hypothesis_id=hypothesis_id, detail=detail)

    @server.tool()
    async def research_freeze(context_ref: str, attempt_id: str | None = None) -> dict:
        """On the user's explicit request, freeze one development candidate for operator-side holdout scoring.

        The study ends its exploration at this point. Use attempt_id or the Coordinator's saved recommendation.
        """
        return await call(context_ref, "freeze", attempt_id=attempt_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def research_evidence(context_ref: str, hypothesis_id: str | None = None, mechanism: str | None = None,
                                outcome: Literal["measured", "observed", "unassessed", "failed", "regression"] | None = None,
                                before: str | None = None, limit: int = 20, attempt_id: str | None = None,
                                  include_history: bool = False) -> dict:
        """Read one full attempt by ID, or a page of evidence. Use before for older pages and include_history
        for all versions of the synthesis and stagnation notices."""
        return await call(context_ref, "evidence", hypothesis_id=hypothesis_id, mechanism=mechanism,
                          outcome=outcome, before=before, limit=limit, attempt_id=attempt_id,
                                     include_history=include_history)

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
        japanese = study_language(state["run"]) == "ja"
        actor = f"{request['client']} {request['role']}"
        title = (f"{actor} からの確認依頼　{request['operation']}" if japanese
                 else f"{actor} requests {request['operation']}")
        message = title + "\n\n" + json.dumps(request["detail"], ensure_ascii=False, indent=2)
        questions = request["questions"]
        if questions:
            native_questions = request["detail"].get("questions", [])
            fields = {f"answer_{i + 1}": (str, Field(description=(native_questions[i].get("question", key)
                                                                  if i < len(native_questions) else key)))
                      for i, key in enumerate(questions)}
            schema = create_model("ResearchAnswers", __base__=ElicitationForm, **fields)
        elif japanese:
            schema = JapaneseRepeatableApprovalResponse if request.get("reusable") else JapaneseApprovalResponse
        else:
            schema = RepeatableApprovalResponse if request.get("reusable") else ApprovalResponse
        problem = "No decision was received."
        try:
            result = await ctx.elicit(message, schema)
        except (McpError, TimeoutError, ValueError) as exc:
            problem = f"The client could not complete the dialog ({type(exc).__name__})."
            result = None
        if result is None or result.action == "cancel":
            state = await call(context_ref, "status")
            if not any(item["id"] == request_id for item in state["approvals"]):
                return {"status": "resolved", "request_id": request_id}
            return {"status": "pending", "request_id": request_id, "message": (
                f"{problem} The native request is still pending. Do not assume the dialog was displayed. "
                "Wait for the user's next turn before retrying research_review."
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
        if not state["run"] or state["approvals"] or waiting(state["run"]):
            return state | {"cursor": after}
        cursor = after
        try:
            async with asyncio.timeout(16):
                async for event in connection.events(context_ref, after):
                    cursor = event["seq"]
                    kind = event["type"]
                    if kind == "research.consultation":
                        review = await call(context_ref, "consultation", review_id=event["data"]["review_id"])
                        if review["status"] in ("answered", "approved", "released", "revision_requested"):
                            continue
                        return {"cursor": cursor, "consultation": review, "event": event}
                    if kind == "session.progress":
                        await ctx.report_progress(cursor, message=f"{event['data']['role']}: {event['data']['item']}")
                    if kind in {"research.stagnation", "evaluation.duplicate", "research.checkpoint"}:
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
    async def research_steer(context_ref: str, message: str, completion_condition: str | None = None,
                             reply_to: str | None = None, audience: Audience = "all") -> dict:
        """Relay a change the user requested for this study, without adding your own research advice.
        The Coordinator always receives it. For Executors use all (live and future), future (not yet
        started), coordinator (none), or a list of active attempt IDs. Quote any new explicit completion condition from the user's
        request. Pass an empty string only when the user asks to remove an earlier completion condition.
        Pass reply_to for a consultation response. Plan feedback revises the plan without starting experiments."""
        return await call(context_ref, "steer", message=message, completion_condition=completion_condition,
                          reply_to=reply_to, audience=audience)

    @server.tool()
    async def research_control(context_ref: str, action: Literal["pause", "resume", "cancel"]) -> dict:
        """Apply the user's explicit request to pause, resume or cancel the study in this conversation."""
        return await call(context_ref, "control", action=action)

    return server


def coordinator_server(connection, *, reader=False):
    server = FastMCP("Eevee Evidence" if reader else "Eevee Coordinator")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def tree_read(hypothesis_id: str | None = None, detail: bool = False,
                        view: Literal["overview", "live", "wiki", "decision", "directions"] = "overview",
                        offset: int = 0, revision: int | None = None) -> dict:
        """Study overview or subtree. Follow next_offset for more branches, trials and index entries.
        Use view='live' for work in progress, approval waits and unreviewed IDs. Hypothesis parent_id is
        conceptual, attempt parent is the starting code.
        Use view='decision' to restore the current strategy, pending work, evidence pointers and current directions.
        Use view='directions' for original numbered user instructions and their review. Follow next_offset.
        For a single original, pass revision=N instead of offset. Revision 0 retrieves the objective.
        Use view='wiki' alone for the map or with a page ID as hypothesis_id for just that page and citations.
        Use hypothesis_evidence(attempt_id=...) for one trial, detail=true for history and full subtree records."""
        return await connection.call("/v1/agent", operation="tree", hypothesis_id=hypothesis_id,
                                     detail=detail, view=view, offset=offset, revision=revision)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def hypothesis_evidence(hypothesis_id: str | None = None, mechanism: str | None = None,
                                  outcome: Literal["measured", "observed", "unassessed", "failed", "regression"] | None = None,
                                  before: str | None = None, limit: int = 20, attempt_id: str | None = None,
                                  include_history: bool = False, detail: bool = False) -> dict:
        """Read one result by ID, or a page of findings and doubts. Use detail=true for the original assignment,
        earlier plan revisions and the full report. Use before for older pages,
        detail=true for full observation fields and include_history for synthesis and stagnation history."""
        return await connection.call("/v1/agent", operation="evidence", hypothesis_id=hypothesis_id,
                                     mechanism=mechanism, outcome=outcome, before=before, limit=limit, attempt_id=attempt_id,
                                     include_history=include_history, detail=detail)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def experiment_plans(attempt_id: str | None = None, include_history: bool = False, offset: int = 0,
                               detail: bool = False, known_revisions: dict[str, int] | None = None) -> dict:
        """Read live assignments and shared plans. For a trial (default your own), also find similar past and
        ongoing work, its results and differences. Unchanged entries reference earlier plans. Optionally
        pass known_revisions keyed by attempt ID to compare against a specific board. Use detail=true
        for all active plans, including after compaction. Use next_offset for more matches. Hints are advisory."""
        return await connection.call("/v1/agent", operation="experiment_plans", attempt_id=attempt_id,
                                     include_history=include_history, offset=offset, detail=detail,
                                     known_revisions=known_revisions)

    if reader:
        @server.tool()
        async def directions_ack(revisions: list[int]) -> dict:
            """Confirm receipt of specific live user directions you have read for this assignment.
            Recover missing text via tree_read(view='directions', revision=N) before confirming."""
            return await connection.call("/v1/agent", operation="directions_ack", revisions=revisions)

        @server.tool()
        async def compute_slot(action: Literal["acquire", "release", "status"]) -> dict:
            """Manage this Executor's shared CPU/GPU slot. Acquire before heavy work, including in light jobs.
            If queued, repeat acquire until granted. Release after the processes finish, before doing light work.
            A retry retains your position. Never release while a background computation is running."""
            return await connection.call("/v1/agent", operation="compute_slot", action=action)

        @server.tool()
        async def experiment_plan(intent: ExperimentPlan, previous_revision: int = 0, detail: bool = False) -> dict:
            """Share your own plan before substantial work. State the question, mechanism, test and new learning.
            For an independent perspective start with framing and search_terms. Questions and tests can be
            inherited from the assignment. Include inputs, assumptions, conditions and family when known. Read concurrent and previous matches.
            To change your plan or explain a deliberate replication, resubmit with the returned plan.revision
            as previous_revision and rationale. No approval is required."""
            return await connection.call("/v1/agent", operation="experiment_plan",
                                         intent=intent.model_dump(exclude_none=True), previous_revision=previous_revision,
                                         detail=detail)

        return server

    @server.tool()
    async def consult_user(kind: Kind, revision: int, summary: str, question: str | None = None,
                           options: list[str] | None = None, recommendation: str | None = None,
                           evidence: list[str] | None = None, hypothesis_id: str | None = None) -> dict:
        """Share a plan, strategy review, progress report or essential question in the study's language.
        Use the latest research mode revision. For plan and strategy give a summary, alternatives, recommendation,
        question and supporting trial IDs. For a necessary user decision use question with the affected hypothesis_id.
        If status is waiting, end the turn. For advisory continue. For open work on independent branches."""
        return await connection.call("/v1/agent", operation="consult_user", kind=kind, revision=revision,
                                     summary=summary, question=question, options=options, recommendation=recommendation,
                                     evidence=evidence, hypothesis_id=hypothesis_id)

    @server.tool()
    async def directions_update(previous: int, through: int, retire: list[int], reason: str,
                                restore: list[int] | None = None, policy: str | None = None) -> dict:
        """Record which original user directions still apply. previous is reviewed_through (initially 0).
        Read every revision through the new 'through' inclusive, paging tree_read(view='directions') as needed.
        Retire only fully superseded, withdrawn, duplicate or completed one-off revisions and explain why.
        Give policy as a concise, self-contained summary of ALL still active directions after this review.
        Preserve priorities, constraints, exceptions and decision conditions with source numbers for recovery.
        Use retire=[] to keep everything. Omitted active instructions stay active. Retain uncertain or partially
        active instructions. Restore by original number. Objective, budget, completion and permissions are separate."""
        return await connection.call("/v1/agent", operation="directions_update", previous=previous,
                                     through=through, retire=retire, reason=reason, restore=restore or [], policy=policy)

    @server.tool()
    async def strategy_update(change: StrategyChange) -> dict:
        """Describe the problem class in problem and the relevant research fields in fields. For each
        direction include approach with field_id, name, principle and practices, then the task-specific
        question, assumption and sources. This creates the field and approach branches before experiments.
        Use a new change_id, previous=strategy.version and evidence_through from tree_read. Upsert full entries by stable ID.
        Cite resolved attempt IDs in evidence, pending attempts in depends_on. Cite returned proposal IDs in
        proposals to pursue, combine or defer them. Use replaces for a split or merge; old IDs retain history.
        Rewrite affected pages with a plain-language takeaway, markdown explaining why, related IDs and versioned
        citations. Keep trial logs in the evidence. Use confirmation to explain
        why revised evidence leaves the text valid. Use placements for a single primary direction. Record considered
        sources per decision, including dependencies whose results you have now read."""
        return await connection.call("/v1/agent", operation="strategy_update", change=change.model_dump())

    @server.tool()
    async def hypothesis_propose(hypothesis: str, rationale: str, test: str,
                                 parent_id: str | None = None, based_on: list[str] | None = None,
                                 mechanism: str | None = None, failure_pattern: str | None = None,
                                 prediction: str | None = None, implementation_check: str | None = None,
                                 baseline_observation_id: str | None = None,
                                 conflicts_with: list[str] | None = None, mechanism_family: str | None = None,
                                 title: str | None = None, assumptions: str | None = None,
                                 direction_id: str | None = None) -> dict:
        """Register an untested idea under a mapped approach using direction_id, or use parent_id for a
        refinement of an existing hypothesis. Use test for evidence of its effect and implementation_check for
        how to verify the mechanism is active. Cite the baseline and relevant or conflicting attempts.
        Set a short, concrete title and record the assumptions or conditions that make this test relevant.
        Set mechanism_family when naming a new direction underneath an existing branch; refinements inherit it."""
        return await connection.call("/v1/agent", operation="hypothesis_propose", hypothesis=hypothesis,
                                     rationale=rationale, test=test, parent_id=parent_id, based_on=based_on,
                                     mechanism=mechanism, failure_pattern=failure_pattern, prediction=prediction,
                                     implementation_check=implementation_check,
                                     baseline_observation_id=baseline_observation_id, conflicts_with=conflicts_with,
                                     mechanism_family=mechanism_family, title=title, assumptions=assumptions,
                                     direction_id=direction_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def hypothesis_compare(hypothesis_ids: list[str] | None = None, parent_id: str | None = None,
                                 estimates: list[HypothesisEstimate] | None = None, offset: int = 0, detail: bool = False) -> dict:
        """Compare the user's objective with investment.recent_submissions and in_flight. What remains fixed?
        For open choices compare a strong alternative beyond the current design with the best refinement.
        Estimate impact, confidence and decision_value (which later choice could change).
        Do not rank by implementation effort or ordinary compute differences. Check priority.preferred and
        priority.stronger_alternatives for trade-offs and progress.best for the current numeric target, if any.
        Use options even before any hypothesis exists. Follow options.next_offset for all options and hypotheses.
        Estimates apply to the whole comparison before paging. Supply hypothesis_ids to focus on exact candidates.
        Use detail=true for full strategy and related evidence. Unassessed options stay available."""
        return await connection.call("/v1/agent", operation="hypothesis_compare", hypothesis_ids=hypothesis_ids,
                                     parent_id=parent_id, offset=offset, detail=detail,
                                     estimates=[item.model_dump() for item in estimates or ()])

    @server.tool()
    async def hypothesis_run(hypothesis_id: str, reason: str | None = None, goal: str | None = None,
                             from_attempt_id: str | None = None, based_on: list[str] | None = None,
                             compared_with: list[str] | None = None, purpose: str | None = None,
                             verification_evaluation: Evaluation | None = None, title: str | None = None,
                             screening_plan: str | None = None, from_baseline: bool = False,
                             decision_id: str | None = None, deliverable: Deliverable | None = None,
                             request_id: str | None = None, workload: Workload | None = None,
                             decision_version: str | None = None, direction_id: str | None = None,
                             alternative: str | None = None, reconsider_when: str | None = None,
                             citations: list[Citation] | None = None, independent: bool | None = None) -> dict:
        """Run a registered hypothesis. Explain the choice and name compared hypotheses and supporting attempts.

        Set independent=true to request a fresh framing before showing the existing strategy and recommendations.
        Set from_baseline=true to start independently even under an existing hypothesis. Otherwise,
        with a scalar evaluation, Eevee starts from the best measured candidate at the closest applicable ancestor (or this
        hypothesis if rerunning it). For a repair, pass the failed attempt as from_attempt_id on the same
        hypothesis, and describe the repair in purpose or goal. Use a new hypothesis for a different mechanism.
        In observations mode, pass from_attempt_id to carry forward a candidate chosen on the evidence.
        With purpose=ablation, start from the evaluated unablated attempt and say which one component to remove.
        An optional verification_evaluation measures the unablated parent and the ablation under the same condition.
        For related variants, use screening_plan to specify a matched comparison and how to choose
        the candidate to evaluate. Use purpose=diagnostic for a report-only check on unchanged code.
        Link decision_id to the strategy. Request a report, a candidate or auto for Executor choice.
        Use workload=light for research or editing that can start without a compute slot. Default compute.
        Reuse request_id only when retrying the same dispatch. Give the trial a short title.
        """
        return await connection.call("/v1/agent", operation="hypothesis_run", hypothesis_id=hypothesis_id,
                                     independent=independent,
                                     reason=reason, goal=goal, from_attempt_id=from_attempt_id, based_on=based_on,
                                     compared_with=compared_with, purpose=purpose, title=title, screening_plan=screening_plan,
                                     from_baseline=from_baseline, workload=workload,
                                     decision_id=decision_id, deliverable=deliverable, request_id=request_id,
                                     decision_version=decision_version, direction_id=direction_id,
                                     alternative=alternative, reconsider_when=reconsider_when,
                                     citations=[r.model_dump(exclude_none=True) for r in citations] if citations else None,
                                     verification_evaluation=verification_evaluation.model_dump(exclude_unset=True)
                                     if verification_evaluation else None)

    @server.tool()
    async def hypothesis_reproduce(attempt_id: str, reason: str | None = None, evaluation: Evaluation | None = None,
                                   decision_id: str | None = None, request_id: str | None = None,
                                   decision_version: str | None = None, direction_id: str | None = None,
                                   alternative: str | None = None, reconsider_when: str | None = None,
                                   citations: list[Citation] | None = None) -> dict:
        """Remeasure an immutable candidate without edits. A new development condition pairs it with the baseline."""
        return await connection.call("/v1/agent", operation="reproduce", attempt_id=attempt_id, reason=reason,
                                     decision_id=decision_id, request_id=request_id,
                                     decision_version=decision_version, direction_id=direction_id,
                                     alternative=alternative, reconsider_when=reconsider_when,
                                     citations=[r.model_dump(exclude_none=True) for r in citations] if citations else None,
                                     evaluation=evaluation.model_dump(exclude_unset=True) if evaluation else None)

    @server.tool()
    async def hypothesis_summarize(hypothesis_id: str, summary: str, evidence: list[str],
                                   conditions: str | None = None, open_question: str | None = None) -> dict:
        """Save findings for a hypothesis, approach, field or root. Cite resolved attempts from its subtree."""
        return await connection.call("/v1/agent", operation="hypothesis_summarize", hypothesis_id=hypothesis_id,
                                     summary=summary, evidence=evidence, conditions=conditions, open_question=open_question)

    @server.tool()
    async def hypothesis_branch(hypothesis_id: str, action: Literal["defer", "reopen"], reason: str,
                                evidence: list[str] | None = None) -> dict:
        """Record why a hypothesis is lower priority now or worth revisiting. Either way it stays runnable."""
        return await connection.call("/v1/agent", operation="hypothesis_branch", hypothesis_id=hypothesis_id,
                                     action=action, reason=reason, evidence=evidence)

    @server.tool()
    async def delegate(goal: str, reason: str | None = None, parent: str | None = None, based_on: list[str] | None = None,
                       purpose: str | None = None, title: str | None = None, decision_id: str | None = None,
                       deliverable: Deliverable | None = None, request_id: str | None = None,
                       workload: Workload | None = None,
                       decision_version: str | None = None, direction_id: str | None = None,
                       alternative: str | None = None, reconsider_when: str | None = None,
                       citations: list[Citation] | None = None, independent: bool | None = None) -> dict:
        """Delegate an independent investigation or diagnostic. Give a reason or reuse decision_id and decision_version. Use
        deliverable=auto for independent design through submission, report for research, candidate for evaluation.
        Use workload=light for research or editing that can start without a compute slot. Default compute.
        Set independent=true to ask for an original framing before showing recommendations, false for full context.
        In hybrid studies, purpose=strategy_review asks the secondary provider for strategic advice as a report.
        Reuse request_id only to retry the same dispatch. For registered hypotheses use hypothesis_run."""
        return await connection.call("/v1/agent", operation="delegate", goal=goal, reason=reason, parent=parent,
                                     independent=independent,
                                     workload=workload,
                                     decision_id=decision_id, deliverable=deliverable, request_id=request_id,
                                     decision_version=decision_version, direction_id=direction_id,
                                     alternative=alternative, reconsider_when=reconsider_when,
                                     citations=[r.model_dump(exclude_none=True) for r in citations] if citations else None,
                                     based_on=based_on, purpose=purpose, title=title)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def attempt_wait(attempt_id: str, detail: bool = False) -> dict:
        """Wait briefly for status, findings or a pending request. Use detail=true for the full assignment and report."""
        return await connection.call("/v1/agent", operation="wait", attempt_id=attempt_id, detail=detail)

    @server.tool()
    async def review_attempt(attempt_id: str, finding: str, doubt: str | None = None, next_action: str | None = None) -> dict:
        """Review a resolved attempt, including failures and gains. Record what it established, a specific
        alternative explanation or validity concern. Omit doubt to accept the reported limitation. Next action is optional."""
        return await connection.call("/v1/agent", operation="review_attempt", attempt_id=attempt_id, finding=finding,
                                     doubt=doubt, next_action=next_action)

    @server.tool()
    async def finish_research(report: str, achieved: bool,
                              reason: Literal["progress", "goal_met", "scope_complete", "diminishing_returns", "blocked"],
                              evidence: list[str] | None = None, candidate_attempt_id: str | None = None) -> dict:
        """Save progress, evidence and next questions. An explicit user completion condition allows a conclusion
        after all resolved attempts are reviewed. Open-ended work continues from a checkpoint.

        Cite observed attempt IDs in evidence and distinguish a tested hypothesis from an unchanged code snapshot.
        Name the measured development candidate in candidate_attempt_id when recommending one.
        """
        return await connection.call("/v1/agent", operation="finish", report=report, achieved=achieved,
                                     reason=reason, evidence=evidence, candidate_attempt_id=candidate_attempt_id)

    return server


def bind_hook(provider, language=DEFAULT_LANGUAGE):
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
        if binding.get("review_pending"):
            print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext":
                f"Eevee has a pending consultation. Read research_status(context_ref='{ref}') before replying. "
                "Use research_steer for feedback or research_mode for plan approval."}}))
        return
    name = LANGUAGES[binding.get("language", language)]
    context = (f"Eevee is connected to this conversation. For Eevee research tools use the latest context_ref {ref}. "
               f"Use {name} for replies, plans and research updates unless the user requests otherwise. "
               "Preserve the user's original requirements, code and quoted evidence. "
               + STUDY_INSTRUCTIONS)
    if runner := binding.get("evaluation_runner"):
        context += f" New studies use the {runner} development evaluator."
        if runner == "local":
            context += " Evaluation commands run in a snapshot copy with the local service's host and network access."
    if binding.get("study_evaluation_runner") and binding["study_evaluation_runner"] != binding.get("evaluation_runner"):
        context += f" The existing study keeps its {binding['study_evaluation_runner']} development evaluator."
    if secondary := binding.get("secondary"):
        context += (f" New studies keep {provider} as Coordinator. Eevee routes a target share of "
                    f"{secondary['ratio']:.1%} of Executors to {secondary['provider']}. "
                    "The Coordinator can request a strategy review from that provider even at 0%. "
                    "Resumed studies keep their saved settings.")
    if binding["run_id"]:
        context += " This conversation already has a research run. Use research_status to inspect it."
        if binding.get("research_mode"):
            context += f" Current research mode: {binding['research_mode']}."
        if binding.get("review_pending"):
            context += " A consultation needs the user's input. Check the pending review and questions."
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}))


def main():
    mode, *args = sys.argv[1:]
    if mode == "hook":
        bind_hook(*args)
        return
    path, token = args
    socket = Path(path)
    connection = Connection(socket, token)
    server = operator_server(connection) if mode == "interface" else coordinator_server(connection, reader=mode == "reader")
    server.run()


if __name__ == "__main__":
    main()
