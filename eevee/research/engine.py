"""Keep native sessions, their workspaces and their decisions attached to a run."""

import asyncio
import json
import os
import shutil
import sys
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

from ..agents.claude import open_claude
from ..agents.cli import AUTH_OVERRIDES, cli
from ..agents.codex import open_codex
from ..agents.permissions import approval_signature
from ..agents.session import Decision, SessionEvents, SessionOptions
from ..evaluation.artifacts import Snapshots, protected_inputs
from ..evaluation.development import evaluate_project, evaluation_contract_id, finite_number
from ..evaluation.sandbox import SandboxError
from .overlap import evaluation_key, exploration_counts, overlap_hints, previous_score
from .prompts import (COORDINATOR_PROMPT, EXECUTOR_PROMPT, PROMPT_VERSION, completion_covers, coordinator_prompt,
                          executor_prompt, observation_excerpt)
from .stagnation import candidates as stagnation_candidates
from .store import RunStore
from .tree import HYPOTHESIS_DETAILS, HypothesisTree, finding, implementation_status, measured_change, recovery_status


ACTIVE = {"queued", "running", "pausing", "cancelling"}
COORDINATOR = ("tree_read", "hypothesis_propose", "hypothesis_compare", "hypothesis_run",
               "hypothesis_reproduce", "hypothesis_summarize", "hypothesis_evidence", "hypothesis_branch", "delegate", "attempt_wait",
               "finish_research")
STOP_REASONS = {"goal_met", "scope_complete", "diminishing_returns", "blocked"}


class RunEngine:
    def __init__(self, project: Path, directory: Path, socket: Path, opener=None):
        self.project, self.directory, self.socket = project, directory, socket
        self.store = RunStore(directory / "runs.sqlite3")
        self.store.recover()
        self.artifacts = Snapshots(directory / "artifacts")
        self.tasks = {}
        self.workers = {}
        self.live = {}
        self.agents = {}
        self.pending = {}
        self.evaluation_claims = {}
        self.changed = asyncio.Event()
        self.opener = opener

    def wake(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def put(self, kind, value, event=None):
        self.store.put(kind, value, event)
        if event:
            self.wake()

    def notify(self, run_id, event, data):
        with self.store.db:
            self.store.event(run_id, event, data)
        self.wake()

    def lookup(self, kind, record_id):
        item = self.store.get(kind, record_id)
        if item is None:
            raise ValueError(f"Unknown {kind} {record_id!r}.")
        return item

    def state(self, run_id, hypothesis_id=None):
        if run_id is None:
            return {"run": None, "attempts": [], "approvals": [], "hypotheses": [], "root_id": None, "stagnation": []}
        run = self.lookup("run", run_id)
        tree = HypothesisTree(self.store, run)
        hypotheses = tree.view(hypothesis_id)
        ids = {node["id"] for node in hypotheses}
        attempts = [item | {"recovery": recovery_status(item)} for item in tree.attempts
                    if item.get("hypothesis_id", item["id"]) in ids]
        return {"run": run, "attempts": attempts, "hypotheses": hypotheses, "root_id": tree.root_id,
                "stagnation": [notice for notice in stagnation_candidates(tree) if notice["branch_id"] in ids],
                "exploration": exploration_counts(tree),
                "approvals": [item for item in self.store.list("approval", run_id) if item["status"] == "pending"]}

    def start(self, provider, conversation, command_id, goal, model, evaluation, permissions=None, *, user_request=None):
        if not goal.strip():
            raise ValueError("Describe the research goal.")
        threshold = (evaluation or {}).get("minimum_improvement")
        if threshold is not None and (not finite_number(threshold) or threshold < 0):
            raise ValueError("Minimum improvement must be a finite nonnegative difference in the metric's units.")
        if existing := self.store.started(provider, conversation, command_id):
            if existing["goal"] != goal or existing["evaluation"] != evaluation:
                raise ValueError("That command ID was already used for a different study.")
            return existing
        current = self.store.current(provider, conversation)
        if current in self.tasks:
            raise ValueError("This conversation already has a running study. Use research_status or research_steer.")
        run_id = uuid4().hex
        run = {"id": run_id, "run_id": run_id, "status": "queued", "goal": goal, "provider": provider,
               "model": model, "evaluation": evaluation, "notes": [], "permissions": permissions or {},
               "user_request": user_request}
        self.store.create(run, provider, conversation, command_id)
        self.wake()
        self.tasks[run_id] = asyncio.create_task(self.coordinate(run_id))
        return run

    def delegate(self, run_id, goal, parent, reason, based_on=None, *, purpose=None):
        run = self.running_study(run_id)
        tree = HypothesisTree(self.store, run)
        source = self.starting_artifact(tree, parent)
        if parent:
            parent_attempt = tree.by_attempt[parent]
            if tree.pruning(parent_attempt.get("hypothesis_id", parent)):
                raise ValueError("Reopen the pruned branch before extending it.")
        return self.enqueue(run, tree, goal, parent, source, reason, based_on, purpose=purpose)

    def enqueue(self, run, tree, goal, parent, artifact, reason, based_on, *, purpose=None, **details):
        if not goal.strip() or not reason.strip():
            raise ValueError("Provide the experiment goal and why it is useful.")
        run_id = run["id"]
        attempt_id = uuid4().hex
        evidence_ids = self.resolved_attempt_ids(run_id, based_on)
        attempt = {"id": attempt_id, "run_id": run_id, "status": "queued", "goal": goal,
                   "parent": parent, "reason": reason, "base": artifact, "based_on": evidence_ids, **details}
        attempt["context"] = self.executor_context(run, tree, attempt, purpose)
        if run.get("conclusion_proposal"):
            self.put("run", run | {"conclusion_proposal": None}, "research.continued")
        self.put("attempt", attempt, "attempt.queued")
        self.workers[attempt_id] = asyncio.create_task(self.execute(attempt))
        return attempt

    def running_study(self, run_id):
        run = self.lookup("run", run_id)
        if run["status"] != "running":
            raise ValueError("Resume the study before adding or dispatching research.")
        return run

    def propose_hypothesis(self, run_id, hypothesis, rationale, test, parent_id=None, based_on=None, *,
                           details=None, baseline_observation_id=None, conflicts_with=None):
        run = self.running_study(run_id)
        tree = HypothesisTree(self.store, run)
        fields = {}
        for key in HYPOTHESIS_DETAILS:
            value = (details or {}).get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"Provide text for {key}.")
            if value and value.strip():
                fields[key] = value.strip()
        if baseline_observation_id:
            if baseline_observation_id != (run.get("baseline_observation") or {}).get("id"):
                raise ValueError("Reference the baseline observation of this study.")
            fields["baseline_observation_id"] = baseline_observation_id
        if conflicts_with:
            fields["conflicts_with"] = self.resolved_attempt_ids(run_id, conflicts_with)
        node = tree.new_hypothesis(hypothesis, rationale, test, parent_id, self.resolved_attempt_ids(run_id, based_on),
                                   details=fields)
        self.put("hypothesis", node, "hypothesis.proposed")
        self.record_stagnation(run)
        return node | {"status": "pending"}

    def compare_hypotheses(self, run_id, hypothesis_ids=None, parent_id=None):
        run = self.lookup("run", run_id)
        tree = HypothesisTree(self.store, run)
        anchor = parent_id or tree.root_id
        rows = tree.view(anchor, selected=hypothesis_ids)
        if hypothesis_ids is None:
            rows = [item for item in rows if item["status"] in {"pending", "needs_retry"}]
        parents = {item["parent_id"] for item in rows if item["parent_id"] is not None}
        related = {}
        for row in rows:
            explicit = (row.get("based_on") or []) + (row.get("conflicts_with") or [])
            recent = [item["id"] for item in tree.related_attempts(row["id"])[:4]]
            related[row["id"]] = [observation_excerpt(finding(tree.by_attempt[key]))
                                  for key in dict.fromkeys([*explicit, *recent]) if key in tree.by_attempt]
        return {"hypotheses": rows, "parents": tree.view(selected=parents) if parents else [],
                "baseline": run.get("baseline_observation"),
                "direction": (run.get("evaluation") or {}).get("direction"), "related_attempts": related,
                "stagnation": stagnation_candidates(tree), "overlap_hints": overlap_hints(tree, rows)}

    def run_hypothesis(self, run_id, hypothesis_id, reason, goal=None, from_attempt_id=None, based_on=None,
                       compared_with=None, purpose=None, verification_evaluation=None):
        run = self.running_study(run_id)
        tree = HypothesisTree(self.store, run)
        node = tree.node(hypothesis_id)
        if hypothesis_id == tree.root_id or tree.pruning(hypothesis_id):
            raise ValueError("Choose an open hypothesis. Reopen a pruned branch before dispatch.")
        alternatives = list(dict.fromkeys(compared_with or ()))
        for key in alternatives:
            tree.node(key)
            if key in {hypothesis_id, tree.root_id}:
                raise ValueError("Compare the selected hypothesis with other hypotheses in this study.")
        if not from_attempt_id and (source := tree.starting_attempt(hypothesis_id)):
            from_attempt_id = source["id"]
        artifact = self.starting_artifact(tree, from_attempt_id)
        goal = goal or f"Hypothesis: {node['hypothesis']}\nReason: {node['rationale']}\nTest: {node['test']}"
        sources = [*node.get("based_on", []), *node.get("conflicts_with", []), *(based_on or ())]
        details = {}
        if purpose == "ablation":
            source = self.selection_candidate(run, from_attempt_id) if from_attempt_id else None
            if source is None:
                raise ValueError("Choose a scored unablated attempt as the starting point.")
            details["verification"] = self.verification(run, "ablation", source, verification_evaluation)
            sources.append(source["id"])
        elif verification_evaluation is not None:
            raise ValueError("Use an ablation or a reproduction to specify a verification evaluation.")
        return self.enqueue(run, tree, goal, from_attempt_id, artifact, reason, sources,
                            hypothesis_id=hypothesis_id, compared_with=alternatives, purpose=purpose, **details)

    def reproduce(self, run_id, attempt_id, reason, evaluation=None):
        run = self.running_study(run_id)
        source = self.selection_candidate(run, attempt_id)
        tree = HypothesisTree(self.store, run)
        node_id = source.get("hypothesis_id", source["id"])
        if tree.pruning(node_id):
            raise ValueError("Reopen the pruned branch before reproducing its result.")
        verification = self.verification(run, "reproduction", source, evaluation)
        return self.enqueue(run, tree, "Re-evaluate the frozen candidate.", attempt_id, source["artifact"],
                            reason, [attempt_id], purpose="reproduction", hypothesis_id=node_id,
                            verification=verification)

    def verification(self, run, kind, source, evaluation):
        primary = run["evaluation"]
        if not primary:
            raise ValueError("Configure an independent evaluation before verifying a candidate.")
        details = {"kind": kind, "reference_attempt_id": source["id"], "reference_artifact": source["artifact"]}
        if evaluation is not None:
            if (evaluation.get("mode") != primary["mode"]
                    or evaluation.get("direction", primary.get("direction", "maximize")) != primary.get("direction", "maximize")
                    or evaluation.get("metric", primary.get("metric")) != primary.get("metric")):
                raise ValueError("Keep the development metric, mode and direction for verification.")
            timeout = evaluation.get("timeout_seconds", 300)
            if not evaluation.get("command") or not finite_number(timeout) or timeout <= 0:
                raise ValueError("Provide a verification command and a positive finite timeout.")
            paths = list(dict.fromkeys(primary.get("protected_paths", []) + evaluation.get("protected_paths", [])))
            evaluation = primary | evaluation | {"protected_paths": paths}
            contract = evaluation_contract_id(evaluation, self.artifacts.manifest(run["baseline"]))
            if contract != run.get("evaluation_contract_id"):
                if primary["mode"] != "number":
                    raise ValueError("A separate verification condition requires a numeric evaluation.")
                details.update(evaluation=evaluation, contract_id=contract)
        return details

    @staticmethod
    def executor_context(run, tree, attempt, purpose):
        node_id = attempt.get("hypothesis_id")
        node = tree.node(node_id) if node_id else {}
        parent = tree.by_attempt.get(attempt["parent"])
        parent_hypothesis = parent.get("hypothesis_id", parent["id"]) if parent else tree.root_id
        ancestry = list(tree.ancestors(node_id or parent_hypothesis))
        related = tree.related_attempts(ancestry[0]["id"])
        discovery = (purpose or "").strip().casefold() == "explore"
        recent = [row["id"] for row in related if row["status"] not in ACTIVE][:3] if not discovery else []
        # Include an older measured regression if it is the latest one on this line of inquiry.
        regression = next((row["id"] for row in related
                           if ((row.get("observation") or {}).get("comparisons") or {}).get("baseline", {}).get("effect")
                           == "worse"), None) if not discovery else None
        sources = dict.fromkeys([*attempt["based_on"], attempt["parent"], *recent, regression])
        evidence = [observation_excerpt(finding(tree.by_attempt[key])) for key in sources if key is not None]
        verification = attempt.get("verification", {})
        return {
            "prompt_version": PROMPT_VERSION, "objective": run.get("user_request") or run["goal"],
            "user_directions": run["notes"], "purpose": purpose, "why_chosen": attempt["reason"],
            "hypothesis": {key: node[key] for key in ("id", "hypothesis", "rationale", "test", "conflicts_with",
                                                     "baseline_observation_id", *HYPOTHESIS_DETAILS) if key in node},
            "starting_artifact": attempt["base"], "starting_attempt_id": attempt["parent"],
            "evaluation": verification.get("evaluation", run.get("evaluation")),
            "evaluation_contract_id": verification.get("contract_id", run.get("evaluation_contract_id")),
            "verification": verification,
            "baseline": observation_excerpt(run.get("baseline_observation") or {}),
            "evidence": evidence,
            "interpretations": [{"hypothesis_id": row["id"], **row["synthesis"]}
                                for row in ancestry if row.get("synthesis") and not discovery],
        }

    @staticmethod
    def starting_artifact(tree, attempt_id):
        if not attempt_id:
            return tree.run["baseline"]
        attempt = tree.by_attempt.get(attempt_id)
        if not attempt or not attempt.get("artifact"):
            raise ValueError("Choose an attempt with a saved artifact in this study.")
        return attempt["artifact"]

    def summarize_hypothesis(self, run_id, hypothesis_id, summary, evidence, *, conditions=None, open_question=None):
        tree = HypothesisTree(self.store, self.lookup("run", run_id))
        node = tree.summarize(hypothesis_id, summary, self.resolved_attempt_ids(run_id, evidence),
                              conditions=conditions, open_question=open_question)
        self.put("hypothesis", node, "hypothesis.summarized")
        return node

    def search_evidence(self, run_id, hypothesis_id=None, mechanism=None, outcome=None, before=None, limit=20):
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("Choose an evidence page size between 1 and 100.")
        tree = HypothesisTree(self.store, self.lookup("run", run_id))
        result = tree.search(hypothesis_id, mechanism, outcome, before, limit)
        notices = self.store.list("stagnation", run_id)
        if hypothesis_id:
            scope = set(tree.subtree(hypothesis_id))
            notices = [notice for notice in notices if notice["branch_id"] in scope]
        return result | {"stagnation_history": notices}

    def record_stagnation(self, run, tree=None):
        if (run.get("evaluation") or {}).get("minimum_improvement") is None:
            return []
        notices = stagnation_candidates(tree or HypothesisTree(self.store, run))
        for notice in notices:
            if self.store.publish_once("stagnation", notice, "research.stagnation"):
                self.wake()
        return notices

    def edit_branch(self, run_id, hypothesis_id, action, reason, evidence=None):
        tree = HypothesisTree(self.store, self.lookup("run", run_id))
        node = tree.edit_branch(hypothesis_id, action, reason, self.resolved_attempt_ids(run_id, evidence))
        event = "hypothesis.pruned" if action == "prune" else "hypothesis.reopened"
        self.put("hypothesis", node, event)
        if action == "reopen":
            self.record_stagnation(tree.run)
        pruned = action == "prune" or tree.pruning(node["parent_id"])
        return node | {"status": "pruned" if pruned else tree.local_status(hypothesis_id)}

    def resolved_attempt_ids(self, run_id, references):
        ids = list(dict.fromkeys(references or ()))
        for key in ids:
            item = self.lookup("attempt", key)
            if item["run_id"] != run_id or item["status"] in ACTIVE:
                raise ValueError("Reference observations from resolved attempts in this study.")
        return ids

    def propose_conclusion(self, run_id, report, achieved, reason, evidence, *, candidate_attempt_id=None):
        run = self.lookup("run", run_id)
        attempts = self.store.list("attempt", run_id)
        if run["status"] != "running" or any(item["status"] in ACTIVE for item in attempts):
            raise ValueError("Wait until active experiments are resolved before proposing a conclusion.")
        if reason not in STOP_REASONS or not report.strip():
            raise ValueError("Give a stopping reason and explain the evidence and remaining directions.")
        evidence = self.resolved_attempt_ids(run_id, evidence)
        if reason in {"goal_met", "diminishing_returns"} and not evidence:
            raise ValueError("Cite the resolved attempts that support this conclusion.")
        measured = [item for item in attempts
                    if item["id"] in evidence and item.get("observation", {}).get("score") is not None]
        changes_measured = any(measured_change(item) for item in measured)
        if reason == "diminishing_returns" and run["evaluation"] and not changes_measured:
            raise ValueError("The cited results have no independently measured candidate change. "
                             "Investigate the measurement, try another direction, or explain a concrete blocker.")
        status = "incomplete"
        if achieved and reason != "blocked":
            if run["evaluation"]:
                if changes_measured or reason == "scope_complete" and measured:
                    status = "completed"
            elif any(item["status"] == "completed" for item in attempts):
                status = "completed"
        proposal = {"id": uuid4().hex, "status": status, "report": report, "reason": reason, "evidence": evidence}
        if candidate_attempt_id:
            candidate = self.selection_candidate(run, candidate_attempt_id)
            proposal["selection"] = {"attempt_id": candidate["id"], "candidate": candidate["artifact"],
                                     "observation_id": candidate["observation"].get("id")}
        self.put("run", run | {"conclusion_proposal": proposal}, "research.conclusion_proposed")
        return {"status": "proposed", "reason": reason}

    def selection_candidate(self, run, attempt_id):
        candidate = self.lookup("attempt", attempt_id)
        observation = candidate.get("observation") or {}
        if (candidate["run_id"] != run["id"] or candidate["status"] != "completed" or not candidate.get("artifact")
                or not finite_number(observation.get("score")) or implementation_status(observation) == "failed"
                or observation.get("contract_id", run.get("evaluation_contract_id")) != run.get("evaluation_contract_id")):
            raise ValueError("Choose a saved candidate that passed independent development evaluation in this study.")
        return candidate

    def freeze(self, run_id, attempt_id=None):
        run = self.lookup("run", run_id)
        previous = self.store.get("final", run_id)
        if previous:
            if attempt_id and attempt_id != previous["attempt_id"]:
                raise ValueError("This study already froze a different candidate.")
            return previous
        if run["status"] in ACTIVE or run_id in self.tasks:
            raise ValueError("Finish or pause the study before freezing a candidate.")
        evaluation = run.get("evaluation") or {}
        if evaluation.get("mode") != "number" or not run.get("baseline"):
            raise ValueError("A final score needs a saved baseline and a numeric development evaluation.")
        selection = (run.get("conclusion") or {}).get("selection") or {}
        attempt_id = attempt_id or selection.get("attempt_id")
        if not attempt_id:
            raise ValueError("Choose the saved attempt to freeze for final evaluation.")
        candidate = self.selection_candidate(run, attempt_id)
        self.artifacts.manifest(run["baseline"])
        self.artifacts.manifest(candidate["artifact"])
        frozen = {
            "id": run_id, "run_id": run_id, "status": "frozen", "attempt_id": attempt_id,
            "baseline": run["baseline"], "candidate": candidate["artifact"],
            "development_observation_id": candidate["observation"].get("id"),
            "development_score": candidate["observation"]["score"],
            "search_contract_id": run.get("evaluation_contract_id"), "search_split": evaluation.get("split"),
            "direction": evaluation.get("direction", "maximize"), "metric": evaluation.get("metric"),
        }
        self.put("final", frozen, "final.frozen")
        return frozen

    async def workspace(self, run_id, name, digest):
        # An agent issuing a Git command here must not discover the user's repo in a parent directory.
        path = self.socket.parent / f"{self.socket.stem}-work" / run_id / name
        if not path.exists():
            path.mkdir(parents=True)
            restore = asyncio.create_task(asyncio.to_thread(self.artifacts.restore, digest, path))
            try:
                try:
                    await asyncio.shield(restore)
                except asyncio.CancelledError:
                    await asyncio.gather(restore, return_exceptions=True)
                    raise
            except BaseException:
                # A failed setup must not be mistaken for a reusable worktree.
                with suppress(OSError):
                    shutil.rmtree(path)
                raise
        return path

    async def coordinate(self, run_id):
        try:
            run = self.lookup("run", run_id)
            if not run.get("baseline"):
                run["baseline"] = await asyncio.to_thread(self.artifacts.save, self.project,
                                                           exclude=self.project / ".arbor")
            if run["evaluation"] and not run.get("evaluation_contract_id"):
                run["evaluation_contract_id"] = evaluation_contract_id(
                    run["evaluation"], self.artifacts.manifest(run["baseline"]))
            workspace = await self.workspace(run_id, "coordinator", run["baseline"])
            start_state = {key: run[key] for key in ("baseline", "evaluation_contract_id") if key in run}
            self.put("run", self.lookup("run", run_id) | start_state | {"status": "running"}, "run.running")
            if run["evaluation"] and "baseline_observation" not in run:
                run["baseline_observation"] = await self.measure(run, run["baseline"], "baseline")
                run["baseline_observation"].setdefault("id", f"obs-{run_id}-baseline")
                run["baseline_observation"].setdefault("contract_id", run["evaluation_contract_id"])
                self.put("run", self.lookup("run", run_id) | {"baseline_observation": run["baseline_observation"]},
                         "evaluation.baseline")
            run = self.lookup("run", run_id)
            tree = HypothesisTree(self.store, run)
            previous = sorted((item for item in tree.attempts if item["status"] not in ACTIVE),
                              key=tree.observation_order)
            observed = {item["id"] for item in previous}
            frontier = set(tree.frontier())
            notes = run["notes"]
            prompt = coordinator_prompt(run, previous[-12:], tree=tree, deciding=bool(previous or frontier),
                                        stagnation=self.record_stagnation(run, tree))
            decision_turn = bool(previous)
            proposal_to_review = None
            async with self.coordinator_session(run, workspace, prompt) as (session, result):
                while True:
                    while True:
                        current = self.lookup("run", run_id)
                        attempts = self.store.list("attempt", run_id)
                        active = [self.workers[item["id"]] for item in attempts if item["id"] in self.workers]
                        fresh = [item for item in attempts
                                 if item["status"] not in ACTIVE and item["id"] not in observed]
                        if not active or fresh or current["status"] != "running" or result.stop_reason == "interrupted":
                            break
                        await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                    if current["status"] == "cancelling":
                        self.put("run", current | {"status": "cancelled"}, "run.cancelled")
                        return
                    if current["status"] == "pausing" or result.stop_reason == "interrupted":
                        self.put("run", current | {"status": "paused"}, "run.paused")
                        return
                    proposal = current.get("conclusion_proposal")
                    tree = HypothesisTree(self.store, current)
                    next_frontier = set(tree.frontier())
                    new_pending = bool(next_frontier - frontier)
                    new_directions = current["notes"] != notes
                    if fresh or proposal and not decision_turn or new_pending and not proposal or new_directions:
                        frontier, notes = next_frontier, current["notes"]
                        observed.update(item["id"] for item in fresh)
                        decision_turn = True
                        # An explicit completion with up-to-date evidence can survive its review turn.
                        needs_review = proposal and (new_directions or not completion_covers(proposal, fresh))
                        proposal_to_review = proposal["id"] if needs_review else None
                        if fresh:
                            self.notify(run_id, "research.observations_delivered", {"attempt_ids": [item["id"] for item in fresh]})
                        prompt = coordinator_prompt(current, sorted(fresh, key=tree.observation_order), tree=tree,
                                                    deciding=True, stagnation=self.record_stagnation(current, tree),
                                                    review_required=bool(needs_review))
                        result = await session.run(prompt)
                        continue
                    if proposal and proposal["id"] != proposal_to_review:
                        status = proposal["status"]
                        self.put("run", current | {"conclusion": proposal, "conclusion_proposal": None,
                                                   "status": status, "report": proposal["report"]}, "research.concluded")
                    else:
                        status = "incomplete"
                        self.put("run", current | {"status": status, "report": result.text})
                    self.notify(run_id, f"run.{status}", {"status": status})
                    return
        except asyncio.CancelledError:
            state = self.lookup("run", run_id)
            status = {"cancelling": "cancelled", "pausing": "paused"}.get(state["status"], "interrupted")
            self.put("run", state | {"status": status}, f"run.{status}")
            raise
        except Exception as exc:
            self.put("run", self.lookup("run", run_id) | {"status": "failed", "error": str(exc)}, "run.failed")
        finally:
            await self.cancel_workers(run_id)
            self.tasks.pop(run_id, None)

    @asynccontextmanager
    async def coordinator_session(self, run, workspace, prompt):
        resume_id = run.get("session_id")
        async with AsyncExitStack() as stack:
            try:
                session = await stack.enter_async_context(self.session(run, workspace, "coordinator", resume_id=resume_id))
                result = await session.run(prompt)
            except Exception as exc:
                if not resume_id or not missing_session(exc):
                    raise
                await stack.aclose()
                self.notify(run["id"], "session.restored_from_study", {"previous_session_id": resume_id})
                session = await stack.enter_async_context(self.session(run, workspace, "coordinator"))
                result = await session.run(prompt)
            yield session, result

    async def execute(self, attempt):
        key, run_id = attempt["id"], attempt["run_id"]
        result = attempt.copy()
        stage = "workspace"
        persisted = False
        try:
            workspace = await self.workspace(run_id, key, attempt["base"])
            run = self.lookup("run", run_id)
            if run["status"] != "running":
                raise asyncio.CancelledError
            self.put("attempt", attempt | {"status": "running"}, "attempt.running")
            if attempt.get("verification", {}).get("kind") == "reproduction":
                artifact = attempt["base"]
                result["execution_status"] = "completed"
                self.record_artifact(result, artifact)
            else:
                stage = "executor"
                try:
                    async with self.session(run, workspace, "executor", key) as session:
                        answer = await session.run(executor_prompt(attempt))
                    execution = "completed" if answer.stop_reason == "finished" else answer.stop_reason
                    result.update(report=answer.text, execution_status=execution)
                except Exception as exc:
                    result.update(execution_status="failed", failure={"stage": stage, "error": str(exc)}, error=str(exc))
                stage = "snapshot"
                artifact = await self.save_candidate(result, workspace)
            execution = result["execution_status"]
            result["status"] = execution if execution in {"interrupted", "failed"} else "completed"
            if run["evaluation"] and result["status"] == "completed":
                stage = "evaluation"
                await self.complete_evaluation(run, result)
                persisted = True
        except asyncio.CancelledError:
            result["status"] = "interrupted"
            result.setdefault("execution_status", "not_started" if stage == "workspace" else "interrupted")
            result["failure"] = {"stage": stage, "error": "Attempt interrupted."}
            if stage == "executor":
                # The native session has closed. Preserve edits it made before interruption.
                try:
                    await self.save_candidate(result, workspace)
                except Exception as exc:
                    result["failure"]["snapshot_error"] = str(exc)
            raise
        except Exception as exc:
            result.update(status="failed", error=str(exc), failure={"stage": stage, "error": str(exc)})
        finally:
            try:
                if not persisted:
                    self.record_attempt(result)
                if result["status"] == "completed":
                    self.record_stagnation(self.lookup("run", run_id))
            finally:
                self.workers.pop(key, None)

    def record_attempt(self, result):
        stored = self.lookup("attempt", result["id"])
        self.put("attempt", stored | result, f"attempt.{result['status']}")

    @asynccontextmanager
    async def claim_evaluation(self, key):
        while key in self.evaluation_claims:
            await asyncio.shield(self.evaluation_claims[key])
        done = asyncio.get_running_loop().create_future()
        self.evaluation_claims[key] = done
        try:
            yield
        finally:
            self.evaluation_claims.pop(key)
            done.set_result(None)

    async def save_candidate(self, result, workspace):
        save = asyncio.create_task(asyncio.to_thread(self.artifacts.save, workspace))
        try:
            artifact = await asyncio.shield(save)
        except asyncio.CancelledError:
            # Once started, finish recording the immutable artifact even when we skip its evaluation.
            artifact, = await asyncio.gather(save, return_exceptions=True)
            if isinstance(artifact, str):
                self.record_artifact(result, artifact)
            raise
        self.record_artifact(result, artifact)
        return artifact

    def record_artifact(self, result, artifact):
        result.update(artifact=artifact, candidate_changed=artifact != result["base"])
        stored = self.lookup("attempt", result["id"])
        self.put("attempt", stored | result | {"status": "running"}, "attempt.artifact_saved")

    async def complete_evaluation(self, run, attempt):
        if attempt.get("verification"):
            attempt["observation"] = await self.evaluate_attempt(run, attempt)
            self.record_attempt(attempt)
            return
        reuse = run["evaluation"].get("reuse_identical") is True
        if reuse:
            async with self.claim_evaluation(evaluation_key(run, attempt)):
                await self.evaluate_with_history(run, attempt, reuse=True)
        else:
            await self.evaluate_with_history(run, attempt, reuse=False)

    async def evaluate_with_history(self, run, attempt, *, reuse):
        original = previous_score(self.store, run, attempt)
        if original:
            attempt["evaluation_duplicate"] = {
                "source_attempt_id": original["id"], "source_observation_id": original["observation"]["id"],
                "status": "reused" if reuse else "measured_again",
            }
            self.notify(run["id"], "evaluation.duplicate", {"attempt_id": attempt["id"], **attempt["evaluation_duplicate"]})
        attempt["observation"] = await self.evaluate_attempt(run, attempt, reused=original if reuse else None)
        # Publish the reusable result before another worker leaves the evaluation claim.
        self.record_attempt(attempt)

    async def evaluate_attempt(self, run, attempt, *, reused=None):
        verification = attempt.get("verification") or {}
        key = attempt["id"]
        references = None
        if verification.get("evaluation"):
            evaluation = run | {"evaluation": verification["evaluation"],
                                "evaluation_contract_id": verification["contract_id"]}
            ablation = verification["kind"] == "ablation"
            control_key = "starting_attempt" if ablation else "baseline"
            control_artifact = attempt["base"] if ablation else run["baseline"]
            control = await self.measure(evaluation, control_artifact, f"{key}-control")
            references = {control_key: control}
        else:
            evaluation = run
        if reused:
            observation = reused["observation"] | {
                "id": f"obs-{key}", "candidate_id": key,
                "reused_from": {"attempt_id": reused["id"], "observation_id": reused["observation"]["id"]},
            }
        else:
            observation = await self.measure(evaluation, attempt["artifact"], key)
        observation.setdefault("id", f"obs-{key}")
        observation.setdefault("contract_id", evaluation["evaluation_contract_id"])
        observation["candidate_changed"] = attempt["candidate_changed"]
        observation["implementation_status"] = implementation_status(observation)
        observation["comparisons"] = self.compare_scores(evaluation, attempt, observation, references=references)
        if references is not None:
            observation["control_observation"] = control
        return observation

    async def measure(self, run, digest, attempt_id):
        evaluation = run["evaluation"]
        observation_id = f"obs-{run['id']}-baseline" if attempt_id == "baseline" else f"obs-{attempt_id}"
        identity = {"id": observation_id, "candidate_id": attempt_id, "contract_id": run["evaluation_contract_id"]}
        protected = evaluation.get("protected_paths", ())
        if protected:
            baseline = protected_inputs(self.artifacts.manifest(run["baseline"]), protected)
            candidate = protected_inputs(self.artifacts.manifest(digest), protected)
            for name, source in baseline.items():
                if source is None or source != candidate[name]:
                    return identity | {"outcome": "invalid", "score": None, "failure_kind": "protected_input",
                                       "error": f"Protected evaluation input missing or changed: {name}"}
        workspace = await self.workspace(run["id"], f"evaluate-{attempt_id}", digest)
        try:
            result = await evaluate_project(shutil.which("codex"), workspace, evaluation,
                                            observation_id, attempt_id, evaluation.get("timeout_seconds", 300))
        except SandboxError as exc:
            return identity | {"outcome": "execution_error", "score": None, "failure_kind": "evaluator_unavailable",
                               "error": str(exc)}
        return asdict(result) | identity

    def compare_scores(self, run, attempt, observation, *, references=None):
        score = observation.get("score")
        if score is None:
            return {}
        if references is None:
            references = {"baseline": run.get("baseline_observation")}
            if attempt["parent"]:
                parent = self.lookup("attempt", attempt["parent"])
                references["starting_attempt"] = parent.get("observation")
        result = {}
        for key, reference in references.items():
            if not reference or reference.get("score") is None:
                continue
            if reference.get("contract_id", run["evaluation_contract_id"]) != observation["contract_id"]:
                continue
            delta = score - reference["score"]
            if run["evaluation"].get("direction") == "minimize":
                delta = -delta
            if not finite_number(delta):
                continue
            effect = "better" if delta > 0 else "worse" if delta < 0 else "equal"
            result[key] = {"observation_id": reference.get("id"), "score": reference["score"],
                           "improvement": delta, "effect": effect}
        return result

    @asynccontextmanager
    async def session(self, run, workspace, role, attempt_id=None, resume_id=None):
        run_id = run["id"]
        key = attempt_id or run_id
        token = token_urlsafe(32)
        self.agents[token] = run_id
        provider = run["provider"]
        env = dict.fromkeys(AUTH_OVERRIDES[provider], "")
        env["CLAUDECODE"] = ""
        coordinator = role == "coordinator"
        system = COORDINATOR_PROMPT if coordinator else EXECUTOR_PROMPT
        # Resume may use a snapshot containing an older copy of Eevee itself.
        mcp = (sys.executable, "-I", "-m", "eevee.run_bridge", "agent", str(self.socket), token) if coordinator else ()
        permissions = run.get("permissions") or {}
        if provider == "codex":
            permissions = {"sandbox": "workspace-write"} | permissions
        options = SessionOptions(cli(provider), str(workspace), env, system, run["model"], None, False, None,
                                 allowed_tools=COORDINATOR if coordinator else (),
                                 tool_timeout=120, persist=True, resume_id=resume_id, mcp_stdio=mcp,
                                 permissions=permissions)

        async def request(interaction):
            return await self.request(run_id, key, role, interaction, workspace)

        events = SessionEvents(request, lambda _text: None,
                               lambda item: self.notify(run_id, "session.progress", {"role": role, "item": item}))
        opener = self.opener or (open_codex if provider == "codex" else open_claude)
        try:
            async with opener(options, events) as session:
                self.live[key] = session
                kind = "run" if coordinator else "attempt"
                self.put(kind, self.lookup(kind, key) | {"session_id": session.id}, "session.connected")
                yield session
        finally:
            self.live.pop(key, None)
            self.agents.pop(token, None)

    async def request(self, run_id, key, role, interaction, workspace=None):
        if not interaction.approvals and not interaction.answer_keys:
            return Decision("cancel")
        run = self.lookup("run", run_id)
        if run["status"] != "running":
            return Decision("cancel")
        request_id = uuid4().hex
        request = {"id": request_id, "run_id": run_id, "status": "pending", "role": role,
                   "subject": key, "client": interaction.client, "operation": interaction.name,
                   "detail": interaction.details, "choices": list(interaction.approvals),
                   "questions": list(interaction.answer_keys)}
        signature = approval_signature(interaction, workspace, run.get("permissions") or {})
        if signature:
            request.update(reusable=True, signature=signature)
            for saved in self.store.list("approval", run_id):
                if saved.get("remember") and saved.get("signature") == signature:
                    self.put("approval", request | {"status": "approve", "reused_from": saved["id"]}, "approval.reused")
                    return Decision("approve")
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = (future, interaction)
        self.put("approval", request, "approval.requested")
        try:
            return await future
        finally:
            self.pending.pop(request_id, None)
            if self.lookup("approval", request_id)["status"] == "pending":
                self.put("approval", request | {"status": "expired"}, "approval.expired")

    def answer(self, run_id, request_id, action, answers, *, remember=False):
        request = self.lookup("approval", request_id)
        if request["run_id"] != run_id or request["status"] != "pending" or request_id not in self.pending:
            raise ValueError("This request is no longer pending in the current study.")
        future, interaction = self.pending[request_id]
        if future.done():
            self.put("approval", request | {"status": "expired"}, "approval.expired")
            raise ValueError("The native session has already closed this request.")
        if action == "cancel":
            raise ValueError("An unanswered dialog leaves the native request pending.")
        if action not in {"decline", *(interaction.approvals or ("answer",))}:
            raise ValueError("The native operation did not offer that decision.")
        result = interaction.normalize_answer(answers) if action == "answer" else None
        remember = remember and action == "approve" and request.get("reusable", False)
        self.put("approval", request | {"status": action, "remember": remember}, "approval.answered")
        future.set_result(Decision(action, result))
        if remember:
            for pending in self.store.list("approval", run_id):
                if pending["status"] != "pending" or pending.get("signature") != request["signature"]:
                    continue
                entry = self.pending.get(pending["id"])
                if entry and not entry[0].done():
                    self.put("approval", pending | {"status": "approve", "reused_from": request_id}, "approval.reused")
                    entry[0].set_result(Decision("approve"))
        return {"status": action}

    async def cancel_workers(self, run_id):
        for item in self.store.list("attempt", run_id):
            key = item["id"]
            if task := self.workers.get(key):
                if not task.cancelling():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if self.workers.pop(key, None) is not None:
                    self.put("attempt", self.lookup("attempt", key) | {"status": "interrupted"}, "attempt.interrupted")

    async def control(self, run_id, action, *, permissions=None):
        run = self.lookup("run", run_id)
        if action == "resume":
            if self.store.get("final", run_id):
                raise ValueError("This study froze its final candidate. Start a separate study to continue exploration.")
            if run_id in self.tasks or run["status"] not in {"paused", "interrupted", "incomplete", "failed", "completed"}:
                raise ValueError("The study cannot be resumed in its current state.")
            if permissions:
                run["permissions"] = permissions
            self.put("run", run | {"status": "queued", "conclusion": None, "conclusion_proposal": None}, "run.resuming")
            self.tasks[run_id] = asyncio.create_task(self.coordinate(run_id))
            return {"status": "queued"}
        if action not in {"pause", "cancel"} or run["status"] not in {"queued", "running"}:
            raise ValueError("The study cannot be stopped in its current state.")
        status = "pausing" if action == "pause" else "cancelling"
        self.put("run", run | {"status": status}, f"run.{status}")
        parent = self.tasks[run_id]
        child_ids = [item["id"] for item in self.store.list("attempt", run_id) if item["id"] in self.workers]
        for key in (run_id, *child_ids):
            if session := self.live.get(key):
                with suppress(Exception):
                    await asyncio.wait_for(session.interrupt(), 3)
        await self.cancel_workers(run_id)
        if not parent.done():
            parent.cancel()
            await asyncio.gather(parent, return_exceptions=True)
        current = self.lookup("run", run_id)
        if current["status"] == status:
            terminal = "paused" if action == "pause" else "cancelled"
            self.put("run", current | {"status": terminal}, f"run.{terminal}")
            self.tasks.pop(run_id, None)
        return {"status": self.lookup("run", run_id)["status"]}

    async def close(self):
        tasks = [*self.tasks.values(), *self.workers.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.store.db.close()


def missing_session(error):
    message = str(error).casefold()
    return ("no rollout found" in message or "no conversation found" in message
            or any(resource in message and ("not found" in message or "does not exist" in message)
                   for resource in ("thread", "session", "conversation")))
