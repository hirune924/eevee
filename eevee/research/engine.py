"""Keep native sessions, their workspaces and their decisions attached to a run."""

import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic
from uuid import uuid4

from ..agents.claude import open_claude
from ..agents.cli import AUTH_OVERRIDES, cli
from ..agents.codex import open_codex
from ..agents.permissions import approval_signature, session_permissions
from ..agents.session import Decision, SessionEvents, SessionOptions
from ..language import DEFAULT_LANGUAGE, LANGUAGES, study_language, validate_language
from ..evaluation.artifacts import Snapshots, protected_inputs
from ..evaluation.development import (DEFAULT_RUNNER, evaluate_project, evaluation_contract_id, finite_number,
                                      stored_runner, validate_runner)
from ..evaluation.sandbox import SandboxError
from .context import DecisionFeed, compact_attempt, compact_knowledge, compact_node, evidence_digest, present, study_overview
from . import briefs, directions, evidence as sources, executor_feed, interaction
from .compaction import Compaction
from .compute import ComputePool, validate_slots
from .wiki import wiki
from .history import TrialHistory
from .overlap import evaluation_key, exploration_counts, overlap_hints, previous_evaluation
from .plans import ExperimentPlan, board, in_flight
from .prompts import (COMPUTE_COORDINATION, COMPUTE_EXECUTION, COORDINATOR_PROMPT, EXECUTOR_PROMPT, HYBRID_PROMPT,
                      DISPATCH_BUDGET, PROMPT_VERSION, completion_covers, coordinator_prompt,
                      executor_prompt, executor_report, needs_framing, observation_excerpt)
from .routing import STRATEGY_REVIEW, executor_assignment, provider_model, secondary_config
from .selection import compare_estimates, improvement_progress, investment_context
from .solution_map import synopsis
from .stagnation import candidates as stagnation_candidates
from .store import RunStore
from .strategy import OPTION_PAGE_SIZE, Strategy, StrategyChange, compact_strategy, decision_context, needs_attention, options
from .tree import (HYPOTHESIS_DETAILS, HypothesisTree, diagnostic_report, implementation_status, measured_change,
                   observed_result, recovery_status)
from .workspaces import Workspaces
from .usage import MeteredSession


ACTIVE = {"queued", "running", "pausing", "cancelling"}
READ_TOOLS = ("tree_read", "hypothesis_evidence", "experiment_plans")
EXECUTOR_TOOLS = (*READ_TOOLS, "experiment_plan", "compute_slot", "directions_ack")
COORDINATOR = (*READ_TOOLS, "hypothesis_propose", "hypothesis_compare", "hypothesis_run",
               "hypothesis_reproduce", "hypothesis_summarize", "hypothesis_branch", "delegate", "attempt_wait",
               "review_attempt", "strategy_update", "directions_update", "consult_user", "finish_research")
COMPLETION_REASONS = {"goal_met", "scope_complete"}
CHECKPOINT_REASONS = {"progress", "diminishing_returns", "blocked"}


class RunEngine:
    def __init__(self, project: Path, directory: Path, socket: Path, opener=None):
        self.project, self.directory, self.socket = project, directory, socket
        self.store = RunStore(directory / "runs.sqlite3")
        self.store.recover()
        self.artifacts = Snapshots(directory / "artifacts")
        self.history = TrialHistory(directory, self.artifacts)
        self.workspaces = Workspaces(socket, self.artifacts, self.history, self.notify)
        self.tasks = {}
        self.workers = {}
        self.live = {}
        self.feeds = {}
        self.executor_feeds = {}
        self.waiting = {}
        self.agents = {}
        self.readers = {}
        self.pending = {}
        self.evaluation_claims = {}
        self.compute_pools = {}
        self.changed = asyncio.Event()
        self.dialogue = interaction.Dialogue(self.store, self.wake)
        self.opener = opener

    def compute_pool(self, run):
        key = run["id"]
        if key not in self.compute_pools:
            self.compute_pools[key] = ComputePool(run.get("compute_slots"))
        return self.compute_pools[key]

    def compute_state(self, run):
        return {"compute": self.compute_pool(run).state()} if run.get("compute_slots") else {}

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

    async def steer(self, run, note, *, config=None, reply_to=None, audience="all"):
        key = run["id"]
        targets = executor_feed.recipients(run, audience, self.executor_feeds, self.store) if note else []
        delivery = executor_feed.record(run, targets)
        updated = self.dialogue.respond(run, note, config=config, reply_to=reply_to, audience=audience,
                                        delivery=delivery)
        cfg = updated["interaction"]
        signal = f"User changed research mode to {cfg['mode']}. " if config else ""
        revision = len(updated["notes"]) if note else None
        signal += f"Interaction revision {cfg['revision']}. Check tree_read(view='live')."
        if note:
            prefix = f"(audience: {audience}) " if audience != "all" else ""
            signal += f"\n[{revision}] {prefix}{note}"
        if delivery:
            for feed in targets:
                feed.outstanding.add(revision)
            deliveries = asyncio.gather(*(executor_feed.deliver(
                self.store, f, self.live[f.attempt_id], revision, note) for f in targets))
            # Register the Coordinator receipt before yielding to the decision loop.
            try:
                result = await self.steer_coordinator(key, signal, revision)
            finally:
                await deliveries
            saved = self.store.get("executor_delivery", delivery["id"])
            return result | {"revision": revision, "executor_deliveries": saved["targets"]}
        return await self.steer_coordinator(key, signal, revision)

    async def steer_coordinator(self, key, signal, revision):
        # An idle native thread has no turn to steer. Wake the decision loop without cancelling its workers.
        if waiter := self.waiting.get(key):
            if not waiter.done():
                waiter.set_result(None)
        elif session := self.live.get(key):
            feed = self.feeds.get(key)
            try:
                with feed.delivery(revision) if feed else nullcontext():
                    await asyncio.wait_for(session.steer(signal), 5)
            except (RuntimeError, TimeoutError):
                pass
            else:
                return {"status": "delivered"}
        return {"status": "saved"}

    def consult(self, run_id, *, evidence=None, hypothesis_id=None, **fields):
        run = self.running_study(run_id)
        if hypothesis_id:
            HypothesisTree(self.store, run).node(hypothesis_id)
        return self.dialogue.publish(run, evidence=self.resolved_attempt_ids(run_id, evidence),
                                     hypothesis_id=hypothesis_id, **fields)

    def lookup(self, kind, record_id):
        item = self.store.get(kind, record_id)
        if item is None:
            raise ValueError(f"Unknown {kind} {record_id!r}.")
        if kind == "attempt" and not item.get("reason") and item.get("decision_version"):
            change = self.store.get("strategy_change", f"{item['run_id']}:{item['decision_version']}")
            if change:
                item["reason"] = next((d["reason"] for d in change["decisions"] if d["id"] == item["decision_id"]), "")
        return item

    def state(self, run_id, hypothesis_id=None, *, detail=True):
        if run_id is None:
            return {"run": None, "attempts": [], "approvals": [], "hypotheses": [], "root_id": None, "stagnation": []}
        run = self.lookup("run", run_id)
        run = run | {"interaction": interaction.state(run)}
        tree = HypothesisTree(self.store, run)
        hypotheses = tree.view(hypothesis_id)
        ids = {node["id"] for node in hypotheses}
        attempts = [item | {"recovery": recovery_status(item)} for item in tree.attempts
                    if item.get("hypothesis_id", item["id"]) in ids]
        strategy = Strategy(tree).view(detail=detail, all_related=hypothesis_id is not None)
        pages = wiki(tree, strategy, hypothesis_id, history=detail)
        if not detail:
            run = run | directions.current(run)
            strategy = compact_strategy(strategy)
            attempts = [compact_attempt(item) for item in attempts]
            hypotheses = [compact_node(item) for item in hypotheses]
        return {"run": run, "attempts": attempts, "hypotheses": hypotheses, "root_id": tree.root_id,
                "executor_deliveries": executor_feed.status(self.store, run_id, detail=detail),
                "strategy": strategy, "wiki": pages,
                "stagnation": [notice for notice in stagnation_candidates(tree) if notice["branch_id"] in ids],
                "exploration": exploration_counts(tree) | {"overview": study_overview(tree, strategy=strategy)},
                "approvals": [item for item in self.store.list("approval", run_id) if item["status"] == "pending"],
                **self.compute_state(run)}

    def agent_view(self, run_id, hypothesis_id=None, *, view="overview", detail=False, offset=0, revision=None):
        """Read a focused projection without changing the live conversation's delta cursor."""
        if revision is not None and (view != "directions" or offset):
            raise ValueError("Use revision only with view='directions' and without offset.")
        if offset and (view not in {"overview", "directions"} or detail):
            raise ValueError("Use offset for overview or direction pages, or omit it for a full read.")
        if view == "overview":
            state = self.state(run_id, hypothesis_id, detail=detail)
            return state if detail else briefs.overview(state, offset)
        run = self.lookup("run", run_id)
        if view == "directions":
            return directions.history(run, offset, revision)
        tree = HypothesisTree(self.store, run)
        if view == "live":
            return briefs.live(tree) | self.compute_state(run) | {
                "executor_deliveries": executor_feed.status(self.store, run_id)}
        if view == "wiki":
            data = wiki(tree, Strategy(tree).view(all_related=True), hypothesis_id, history=detail)
            if hypothesis_id:
                if "page" not in data:
                    raise ValueError("Choose a page ID from wiki.index.")
                data.pop("index")
            return {"wiki": data}
        if view == "decision":
            return {"run": present(run, "id", "goal", "language", "user_request", "completion_condition",
                                   "max_attempts", "compute_slots", "checkpoint", "evaluation", "evaluation_contract_id", "secondary")
                           | {"interaction": interaction.state(run)}
                           | directions.current(run),
                    "baseline": run.get("baseline_observation"), "strategy": decision_context(tree, full=True),
                    "progress": improvement_progress(tree), "investment": investment_context(tree),
                    "in_flight": in_flight(tree), "frontier": tree.frontier(), "unreviewed": tree.unreviewed(),
                    "stagnation": stagnation_candidates(tree),
                    "more": "tree_read(detail=true) for full history or hypothesis_evidence(attempt_id=...) for any trial."}
        raise ValueError("Choose overview, live, wiki, directions or decision.")

    def directions_update(self, run_id, previous, through, retire, reason, restore=(), policy=None):
        with self.store.writing():
            run = self.running_study(run_id)
            review = directions.review(run, previous, through, retire, reason, restore, policy)
            self.store.save_directions(run, review)
        self.wake()
        return review

    def start(self, provider, conversation, command_id, goal, model, evaluation, permissions=None, *,
              user_request=None, completion_condition=None, max_attempts=None, secondary=None, interaction_config=None,
              language=DEFAULT_LANGUAGE, evaluation_runner=DEFAULT_RUNNER, compute_slots=None):
        validate_language(language)
        validate_runner(evaluation_runner)
        validate_slots(compute_slots)
        config = interaction.settings(**(interaction_config or {"mode": "auto"}))
        secondary = secondary_config(provider, secondary)
        if not goal.strip():
            raise ValueError("Describe the research goal.")
        completion_condition = explicit_condition(completion_condition, user_request)
        if max_attempts is not None and (type(max_attempts) is not int or max_attempts < 1):
            raise ValueError("Use a positive integer for max_attempts or omit it.")
        threshold = (evaluation or {}).get("minimum_improvement")
        if threshold is not None and (not finite_number(threshold) or threshold < 0):
            raise ValueError("Minimum improvement must be a finite nonnegative difference in the metric's units.")
        if existing := self.store.started(provider, conversation, command_id):
            requested = evaluation
            saved = existing.get("evaluation") or {}
            if evaluation and "timeout_seconds" in saved:
                requested = {"timeout_seconds": None, **requested}
            if evaluation and "runner" in saved:
                requested = requested | {"runner": evaluation_runner}
            if (existing["goal"] != goal or existing["evaluation"] != requested
                    or study_language(existing) != language
                    or existing.get("initial_interaction", interaction.settings("auto")) != config
                    or existing.get("secondary") != secondary
                    or existing.get("max_attempts") != max_attempts
                    or existing.get("compute_slots") != compute_slots
                    or existing.get("completion_condition") != completion_condition):
                raise ValueError("That command ID was already used for a different study.")
            return existing
        current = self.store.current(provider, conversation)
        if current in self.tasks:
            raise ValueError("This conversation already has a running study. Use research_status or research_steer.")
        run_id = uuid4().hex
        # Pin the operator's runner for the whole study, including later verification commands.
        if evaluation:
            evaluation = {"timeout_seconds": None, **evaluation, "runner": evaluation_runner}
            timeout = evaluation["timeout_seconds"]
            if timeout is not None and (not finite_number(timeout) or timeout <= 0):
                raise ValueError("Provide a positive finite evaluation timeout or omit it.")
        run = {"id": run_id, "run_id": run_id, "status": "queued", "goal": goal, "provider": provider,
               "model": model, "language": language, "evaluation": evaluation, "notes": [], "permissions": permissions or {},
               "user_request": user_request, "completion_condition": completion_condition,
               "initial_interaction": config, "interaction": interaction.begin(config)}
        if max_attempts is not None:
            run["max_attempts"] = max_attempts
        if compute_slots is not None:
            run["compute_slots"] = compute_slots
        if secondary:
            run["secondary"] = secondary
        self.store.create(run, provider, conversation, command_id)
        self.wake()
        self.tasks[run_id] = asyncio.create_task(self.coordinate(run_id))
        return run

    def delegate(self, run_id, goal, parent=None, reason=None, based_on=None, *, purpose=None, title=None,
                 decision_id=None, deliverable=None, request_id=None, **choice):
        run = self.running_study(run_id)
        tree = HypothesisTree(self.store, run)
        source = self.starting_artifact(tree, parent)
        return self.enqueue(run, tree, goal, parent, source, reason, based_on, purpose=purpose, title=title,
                            decision_id=decision_id, deliverable=deliverable, request_id=request_id, **choice)

    def enqueue(self, run, tree, goal, parent, artifact, reason, based_on, *, purpose=None, title=None,
                decision_id=None, deliverable=None, request_id=None, decision_version=None, direction_id=None,
                alternative=None, reconsider_when=None, citations=None, workload=None, independent=None, **details):
        if not goal.strip() or not (decision_id or (reason or "").strip()):
            raise ValueError("Provide the experiment goal and why it is useful.")
        if title is not None and not isinstance(title, str):
            raise ValueError("Use text for the trial title.")
        if independent is not None:
            if type(independent) is not bool:
                raise ValueError("Use a boolean for independent framing.")
            details["independent"] = independent
        if workload is not None:
            if workload not in ("compute", "light"):
                raise ValueError("Choose compute or light for workload.")
            details["workload"] = workload
        run_id = run["id"]
        if run.get("secondary") and (purpose or "").strip().casefold() == STRATEGY_REVIEW:
            if details.get("hypothesis_id") or deliverable == "candidate":
                raise ValueError("Use delegate with deliverable=report for a strategy review.")
            deliverable = "report"
        if deliverable is not None:
            if deliverable not in ("report", "candidate", "auto"):
                raise ValueError("Choose report, candidate or auto.")
            if details.get("verification") and deliverable != "candidate":
                raise ValueError("A controlled verification requires an evaluated candidate.")
            details["deliverable"] = deliverable
        extras = {k: v for k, v in dict(decision_version=decision_version, direction_id=direction_id,
                                         alternative=alternative, reconsider_when=reconsider_when,
                                         citations=citations).items() if v is not None}
        if request_id is not None:
            if not isinstance(request_id, str) or not request_id.strip():
                raise ValueError("Use a nonempty dispatch request ID.")
            origin = details.get("requested_start", parent)
            signature = sha256(json.dumps([goal, origin, reason, based_on, purpose, title, decision_id, details | extras],
                                          sort_keys=True).encode()).hexdigest()
            for previous in tree.attempts:
                if previous.get("request_id") == request_id:
                    if previous["request_signature"] != signature:
                        raise ValueError("This request ID was already used for a different dispatch.")
                    return previous
            details.update(request_id=request_id, request_signature=signature)
        interaction.check_dispatch(run, tree, deliverable, details.get("hypothesis_id"), details.get("verification"))
        if interaction.state(run)["mode"] == "plan":
            details["planning_research"] = True
        strategy = Strategy(tree)
        assignment = strategy.assignment(decision_id, details.get("hypothesis_id"),
                                         decision_version=decision_version, direction_id=direction_id)
        attempt_id = uuid4().hex
        evidence_ids = self.resolved_attempt_ids(run_id, based_on)
        change = None
        if decision_id:
            decision = strategy.decisions[decision_id]
            if alternative or reconsider_when or citations:
                raise ValueError("Revise the shared decision via strategy_update or dispatch with a new reason.")
            if reason and reason != decision["reason"]:
                details["assignment_note"] = reason
            evidence_ids = list(dict.fromkeys([*evidence_ids, *decision.get("evidence", [])]))
        else:
            decision_id = "dispatch-" + attempt_id
            version = uuid4().hex
            decision = {"id": decision_id, "choose": goal, "direction": assignment.get("direction_id"),
                        "reason": reason, "alternative": alternative, "reconsider_when": reconsider_when,
                        "evidence": evidence_ids, "citations": citations or []}
            change = StrategyChange(change_id=version, previous=strategy.version, evidence_through=strategy.through,
                                    decisions=[decision])
            assignment.update(decision_id=decision_id, decision_version=version, strategy_version=version)
        attempt = {"id": attempt_id, "run_id": run_id, "status": "queued", "goal": goal,
                   "parent": parent, "base": artifact, "based_on": evidence_ids, **details, **assignment,
                   "dispatch_pending": True, "user_revision": len(run.get("notes", [])),
                   "interaction_revision": interaction.state(run)["revision"]}
        if title and title.strip():
            attempt["title"] = title.strip()
        attempt.update(executor_assignment(run, tree, attempt, purpose))
        if provider := attempt.get("provider"):
            model = provider_model(run, provider)
            if provider == run["provider"] and not model:
                model = getattr(self.live.get(run_id), "model", None)
            if model:
                attempt["requested_model"] = model
        attempt["context"] = self.executor_context(run, tree, attempt, purpose, decision)
        # No awaits between reading the study and committing. Verify the head inside the write lock.
        with self.store.writing():
            current = self.running_study(run_id)
            if (current.get("notes") != run.get("notes") or self.store.latest_change(run_id) != strategy.version
                    or interaction.state(current) != interaction.state(run)):
                raise ValueError("The study changed. Check tree_read before dispatch.")
            if change:
                self._append_change(run, strategy, change)
            self.store.dispatch(current, attempt)
        self.wake()
        self.workers[attempt_id] = asyncio.create_task(self.execute(attempt))
        return attempt | {"reason": decision["reason"]}

    def running_study(self, run_id):
        run = self.lookup("run", run_id)
        if run["status"] != "running":
            raise ValueError("Resume the study before adding or dispatching research.")
        return run

    def experiment_plans(self, run_id, attempt_id=None, *, include_history=False, offset=0):
        tree = HypothesisTree(self.store, self.lookup("run", run_id))
        return board(tree, attempt_id, include_history=include_history, offset=offset)

    def strategy_update(self, run_id, payload):
        change = StrategyChange.model_validate(payload)
        key = f"{run_id}:{change.change_id}"
        with self.store.writing():
            run = self.running_study(run_id)
            if existing := self.store.get("strategy_change", key):
                stored = {k: existing[k] for k in StrategyChange.model_fields if k in existing}
                if StrategyChange.model_validate(stored) != change:
                    raise ValueError("Use a new change ID for a different update.")
                return existing
            strategy = Strategy(HypothesisTree(self.store, run))
            record = self._append_change(run, strategy, change)
        self.wake()
        return record

    def _append_change(self, run, strategy, change):
        run_id = run["id"]
        record = change.model_dump(exclude_none=True) | strategy.prepare(change)
        record.update(id=f"{run_id}:{change.change_id}", run_id=run_id, user_revision=len(run.get("notes", [])))
        self.store.append("strategy_change", record, "strategy.updated")
        return record

    def publish_plan(self, run_id, attempt_id, intent, previous_revision=0):
        intent = ExperimentPlan.model_validate(intent).model_dump(exclude_none=True)
        if type(previous_revision) is not int or previous_revision < 0:
            raise ValueError("Use the current plan revision or 0 for a first plan.")
        with self.store.writing():
            tree = HypothesisTree(self.store, self.running_study(run_id))
            attempt = tree.by_attempt.get(attempt_id)
            if not attempt or attempt["status"] != "running":
                raise ValueError("Only the live Executor can publish its current trial plan.")
            context = attempt.get("context") or {}
            hypothesis = context.get("hypothesis") or {}
            intent.setdefault("question", hypothesis.get("hypothesis") or attempt["goal"])
            if hypothesis.get("test"):
                intent.setdefault("test", hypothesis["test"])
            if hypothesis.get("assumptions"):
                intent.setdefault("assumptions", hypothesis["assumptions"])
            if context.get("screening_plan"):
                intent.setdefault("conditions", context["screening_plan"])

            def comparison():
                response = board(tree, attempt_id)
                if context.get("independent") and previous_revision == 0:
                    response.update(strategy=decision_context(tree), study_overview=study_overview(tree, with_questions=True))
                    source = self.attempt_detail(run_id, attempt_id)
                    self.add_assignment_reason(source)
                    deferred = present(source["context"], "decision", "direction", "research_field", "hypothesis",
                                       "interpretations", "why_chosen", "best_at_dispatch", "investment", "stagnation")
                    deferred["evidence"] = [executor_feed.prior_result(row) for row in context.get("evidence", [])]
                    response["assignment_background"] = deferred
                return response

            current = attempt.get("plan") or {}
            revision = current.get("revision", 0)
            if current.get("intent") == intent:
                return comparison()
            if previous_revision != revision:
                raise ValueError(f"Plan has changed. Read experiment_plans and revise from version {revision}.")
            attempt["plan"] = plan = {"id": f"{attempt_id}:{revision + 1}", "attempt_id": attempt_id,
                                      "run_id": run_id, "revision": revision + 1, "intent": intent,
                                      "first_publication": current.get("first_publication", len(tree.plans) + 1)}
            result = comparison()
            plan["compared"] = [{"attempt_id": item["attempt_id"], "revision": item["revision"]}
                                for item in result["matches"]]
            self.store.append("experiment_plan", plan, "experiment.plan_published")
        self.wake()
        return result

    def propose_hypothesis(self, run_id, hypothesis, rationale, test, parent_id=None, based_on=None, *,
                           details=None, baseline_observation_id=None, conflicts_with=None, direction_id=None):
        run = self.running_study(run_id)
        tree = HypothesisTree(self.store, run)
        if direction_id is not None:
            branch = tree.solution_map.branch_id(direction_id)
            if not branch:
                raise ValueError("Use the direction ID of a mapped approach from tree_read.")
            if not parent_id or parent_id == tree.root_id:
                parent_id = branch
            elif (tree.approach(parent_id) or {}).get("id") != branch:
                raise ValueError("Choose a parent in the specified approach, or omit direction_id to inherit.")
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
        node["origin_id"] = node["parent_id"]
        self.put("hypothesis", node, "hypothesis.proposed")
        self.record_stagnation(run)
        return node | {"status": "pending"}

    def compare_hypotheses(self, run_id, hypothesis_ids=None, parent_id=None, *, estimates=None, offset=0,
                           detail=True):
        run = self.lookup("run", run_id)
        tree = HypothesisTree(self.store, run)
        anchor = parent_id or tree.root_id
        rows = tree.view(anchor, selected=hypothesis_ids)
        if hypothesis_ids is None:
            rows = [item for item in rows if item["status"] in {"pending", "needs_retry"}]
        # Rank the complete comparison before paging. Explicit comparisons always include every requested row.
        choices = options(tree, rows, offset)
        priority = compare_estimates(rows, estimates)
        if not detail and hypothesis_ids is None and (len(rows) > OPTION_PAGE_SIZE or offset):
            end = offset + OPTION_PAGE_SIZE
            estimated = {e["hypothesis_id"] for e in priority["estimates"]}
            rows = [row for i, row in enumerate(rows) if offset <= i < end or row["id"] in estimated]
            priority["unassessed_total"] = len(priority["unassessed"])
            priority["unassessed"] = [row["id"] for row in rows if row["id"] not in estimated]
        parents = {item["parent_id"] for item in rows if item["parent_id"] is not None}
        related = {}
        for row in rows:
            row.pop("expected_cost", None)  # Keep legacy estimates in the archive, out of new comparisons.
            explicit = (row.get("based_on") or []) + (row.get("conflicts_with") or [])
            recent = [item["id"] for item in tree.related_attempts(row["id"])[:4]]
            evidence = [evidence_digest(tree.by_attempt[key])
                        for key in dict.fromkeys([*explicit, *recent]) if key in tree.by_attempt]
            related[row["id"]] = evidence if detail else [observation_excerpt(item) for item in evidence]
        for row in rows:
            row["knowledge"] = compact_knowledge(row)
        result = {"hypotheses": rows, "options": choices,
                  "parents": [compact_node(row) for row in tree.view(selected=parents)] if parents else [],
                  "strategy": decision_context(tree, full=detail), "investment": investment_context(tree),
                  "priority": priority, "progress": improvement_progress(tree), "in_flight": in_flight(tree),
                  "baseline": run.get("baseline_observation"),
                  "direction": (run.get("evaluation") or {}).get("direction"), "related_attempts": related,
                  "stagnation": stagnation_candidates(tree), "overlap_hints": overlap_hints(tree, rows)}
        return result if detail else briefs.comparison(result)

    def run_hypothesis(self, run_id, hypothesis_id, reason=None, goal=None, from_attempt_id=None, based_on=None,
                       compared_with=None, purpose=None, verification_evaluation=None, title=None, screening_plan=None,
                       from_baseline=False, decision_id=None, deliverable=None, request_id=None, **choice):
        run = self.running_study(run_id)
        tree = HypothesisTree(self.store, run)
        node = tree.node(hypothesis_id)
        if hypothesis_id == tree.root_id or node.get("kind"):
            raise ValueError("Choose a concrete hypothesis. Register it under the approach with hypothesis_propose.")
        alternatives = list(dict.fromkeys(compared_with or ()))
        for key in alternatives:
            tree.node(key)
            if key in {hypothesis_id, tree.root_id}:
                raise ValueError("Compare the selected hypothesis with other hypotheses in this study.")
        if from_baseline and from_attempt_id:
            raise ValueError("Choose the baseline or a starting attempt, not both.")
        requested_start = "baseline" if from_baseline else from_attempt_id or "inherit"
        if not from_baseline and not from_attempt_id and (source := tree.starting_attempt(hypothesis_id)):
            from_attempt_id = source["id"]
        artifact = self.starting_artifact(tree, from_attempt_id)
        goal = goal or f"Hypothesis: {node['hypothesis']}\nReason: {node['rationale']}\nTest: {node['test']}"
        sources = [*node.get("based_on", []), *node.get("conflicts_with", []), *(based_on or ())]
        details = {"requested_start": requested_start}
        if screening_plan:
            details["screening_plan"] = screening_plan.strip()
        if purpose == "ablation":
            source = self.selection_candidate(run, from_attempt_id) if from_attempt_id else None
            if source is None:
                raise ValueError("Choose an evaluated unablated attempt as the starting point.")
            details["verification"] = self.verification(run, "ablation", source, verification_evaluation)
            sources.append(source["id"])
        elif verification_evaluation is not None:
            raise ValueError("Use an ablation or a reproduction to specify a verification evaluation.")
        return self.enqueue(run, tree, goal, from_attempt_id, artifact, reason, sources,
                            decision_id=decision_id, deliverable=deliverable, request_id=request_id,
                            hypothesis_id=hypothesis_id, compared_with=alternatives, purpose=purpose, title=title, **details, **choice)

    def reproduce(self, run_id, attempt_id, reason=None, evaluation=None, *, decision_id=None, request_id=None, **choice):
        run = self.running_study(run_id)
        source = self.selection_candidate(run, attempt_id)
        tree = HypothesisTree(self.store, run)
        node_id = source.get("hypothesis_id", source["id"])
        verification = self.verification(run, "reproduction", source, evaluation)
        return self.enqueue(run, tree, "Re-evaluate the frozen candidate.", attempt_id, source["artifact"],
                            reason, [attempt_id], purpose="reproduction", hypothesis_id=node_id,
                            verification=verification, decision_id=decision_id, request_id=request_id, **choice)

    def verification(self, run, kind, source, evaluation):
        primary = run["evaluation"]
        if not primary:
            raise ValueError("Configure an independent evaluation before verifying a candidate.")
        details = {"kind": kind, "reference_attempt_id": source["id"], "reference_artifact": source["artifact"]}
        if evaluation is not None:
            if "runner" in evaluation and evaluation["runner"] != stored_runner(primary):
                raise ValueError("Keep the study's development evaluation runner for verification.")
            if (evaluation.get("mode") != primary["mode"]
                    or evaluation.get("direction", primary.get("direction", "maximize")) != primary.get("direction", "maximize")
                    or evaluation.get("metric", primary.get("metric")) != primary.get("metric")):
                raise ValueError("Keep the development metric, mode and direction for verification.")
            timeout = evaluation.get("timeout_seconds")
            if not evaluation.get("command") or timeout is not None and (not finite_number(timeout) or timeout <= 0):
                raise ValueError("Provide a verification command and optionally a positive finite timeout.")
            paths = list(dict.fromkeys(primary.get("protected_paths", []) + evaluation.get("protected_paths", [])))
            evaluation = primary | evaluation | {"protected_paths": paths}
            contract = evaluation_contract_id(evaluation, self.artifacts.manifest(run["baseline"]))
            if contract != run.get("evaluation_contract_id"):
                if primary["mode"] == "exit_code":
                    raise ValueError("Use the original command for an exit-code verification.")
                details.update(evaluation=evaluation, contract_id=contract)
        return details

    @staticmethod
    def executor_context(run, tree, attempt, purpose, decision=None):
        node_id = attempt.get("hypothesis_id")
        node = tree.node(node_id) if node_id else {}
        parent = tree.by_attempt.get(attempt["parent"])
        parent_hypothesis = parent.get("hypothesis_id", parent["id"]) if parent else tree.root_id
        ancestry = list(tree.ancestors(node_id or parent_hypothesis))
        related = tree.related_attempts(ancestry[0]["id"])
        discovery = (purpose or "").strip().casefold() == "explore"
        review = attempt.get("routing_reason") == STRATEGY_REVIEW
        assignment = {}
        if tree.solution_map.problem:
            assignment["problem"] = tree.solution_map.problem
        if decision:
            assignment["decision"] = {"id": decision["id"], "version": attempt.get("decision_version")}
        if direction_id := attempt.get("direction_id"):
            direction = tree.solution_map.directions[direction_id]
            assignment["direction"] = {k: direction[k] for k in ("id", "approach", "question", "assumption", "sources")
                                       if k in direction}
            if approach := direction.get("approach"):
                assignment["research_field"] = tree.solution_map.fields[approach["field_id"]]
                mapped = list(tree.ancestors(tree.solution_map.branch_id(direction_id)))
                paths = mapped + ancestry if node_id else mapped
                ancestry = list({row["id"]: row for row in paths}.values())
        recent = [row["id"] for row in related if row["status"] not in ACTIVE][:3]
        # Include an older measured regression if it is the latest one on this line of inquiry.
        regression = next((row["id"] for row in related
                           if ((row.get("observation") or {}).get("comparisons") or {}).get("baseline", {}).get("effect")
                           == "worse"), None)
        sources = dict.fromkeys([*attempt["based_on"], attempt["parent"], *recent, regression])
        evidence = []
        for key in sources:
            if key is None:
                continue
            prior = tree.by_attempt[key]
            row = observation_excerpt(evidence_digest(prior))
            if row.get("review") and (method := (prior.get("report_sections") or {}).get("method")):
                row["actual_method"] = method
            evidence.append(row)
        verification = attempt.get("verification", {})
        progress = improvement_progress(tree)
        independent = attempt.get("independent", discovery and not node_id)
        strategy = {}
        if (discovery or review) and not independent:
            strategy = decision_context(tree)
            strategy["more"] = "Read tree_read(view='decision') for the full map, and view='wiki' for supporting pages."
        return {
            "prompt_version": PROMPT_VERSION, "objective": run.get("user_request") or run["goal"],
            **({"independent": True, "counterexamples": [
                {"attempt_id": row["attempt_id"], "doubt": row["review"]["doubt"]}
                for row in evidence if (row.get("review") or {}).get("doubt")]} if independent else {}),
            "in_flight": in_flight(tree),
            **assignment, "deliverable": attempt.get("deliverable"),
            **directions.assignment(run, attempt.get("id")), "purpose": purpose,
            "assignment_note": attempt.get("assignment_note"),
            "hypothesis": {key: node[key] for key in ("id", "hypothesis", "rationale", "test", "conflicts_with",
                                                     "baseline_observation_id", *HYPOTHESIS_DETAILS) if key in node},
            "starting_artifact": attempt["base"], "starting_attempt_id": attempt["parent"],
            "best_at_dispatch": progress["best"] if progress and not verification.get("evaluation") else None,
            "screening_plan": attempt.get("screening_plan"),
            "evaluation": verification.get("evaluation", run.get("evaluation")),
            "evaluation_contract_id": verification.get("contract_id", run.get("evaluation_contract_id")),
            "verification": verification,
            "baseline": observation_excerpt(run.get("baseline_observation") or {}),
            "evidence": evidence,
            "interpretations": [{"hypothesis_id": row["id"], "summary": synopsis(summary),
                                 "page_version": summary.get("page_version"), "conditions": summary.get("conditions"),
                                 "open_question": summary.get("open_question"),
                                 "changed_sources": tree.page_changes.get(row["id"], [])}
                                for row in ancestry if (summary := row.get("synthesis"))],
            **({"study_overview": study_overview(tree, with_questions=True),
                "strategy": strategy} if strategy else {}),
            **({"investment": investment_context(tree), "stagnation": stagnation_candidates(tree),
                "progress": progress} if review else {}),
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
        if hypothesis_id == tree.root_id or node.get("kind") in ("field", "approach"):
            strategy = Strategy(tree)
            page = {"node_id": hypothesis_id, "markdown": summary, "evidence": evidence,
                    "conditions": conditions, "open_question": open_question}
            self.strategy_update(run_id, {"change_id": uuid4().hex, "previous": strategy.version,
                                          "evidence_through": strategy.through, "pages": [page]})
            return node
        self.put("hypothesis", tree.solution_map.for_storage(node), "hypothesis.summarized")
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

    def attempt_detail(self, run_id, attempt_id):
        attempt = self.lookup("attempt", attempt_id)
        if attempt["run_id"] != run_id:
            raise ValueError("That experiment belongs to another study.")
        review = self.store.get("attempt_review", attempt_id)
        if review and review.get("observation_revision") == attempt.get("observation_revision"):
            attempt["review"] = review
        plans = [plan for plan in self.store.list("experiment_plan", run_id) if plan["attempt_id"] == attempt_id]
        if plans:
            attempt.update(plan=plans[-1], plan_history=plans)
        if version := attempt.get("decision_version"):
            record = self.store.get("strategy_change", f"{run_id}:{version}") or {}
            for decision in record.get("decisions", []):
                if decision["id"] == attempt.get("decision_id"):
                    attempt["decision"] = decision | {"version": version, "references":
                        record.get("decision_refs", {}).get(decision["id"], [])}
        old = sources.history(self.store, attempt)
        if review and "review" not in attempt:
            old["review_history"].append(review)
        return attempt | old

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
        if action == "prune":
            action = "defer"  # Older Coordinator sessions may still send the previous action.
        node = tree.edit_branch(hypothesis_id, action, reason, self.resolved_attempt_ids(run_id, evidence))
        event = "hypothesis.deferred" if action == "defer" else "hypothesis.reopened"
        self.put("hypothesis", tree.solution_map.for_storage(node), event)
        return node | {"status": tree.local_status(hypothesis_id)}

    def resolved_attempt_ids(self, run_id, references):
        ids = list(dict.fromkeys(references or ()))
        for key in ids:
            item = self.lookup("attempt", key)
            if item["run_id"] != run_id or item["status"] in ACTIVE:
                raise ValueError("Reference observations from resolved attempts in this study.")
        return ids

    def review_attempt(self, run_id, attempt_id, finding, doubt=None, next_action=None):
        self.running_study(run_id)
        self.resolved_attempt_ids(run_id, [attempt_id])
        attempt = self.lookup("attempt", attempt_id)
        doubt = doubt or (attempt.get("report_sections") or {}).get("limitations")
        if not finding.strip() or not (doubt or "").strip():
            raise ValueError("Record the finding and a specific doubt or refer to the reported limitation.")
        review = {"id": attempt_id, "run_id": run_id, "observation_revision": attempt.get("observation_revision"),
                  "finding": finding.strip(), "doubt": doubt.strip()}
        if next_action and next_action.strip():
            review["next_action"] = next_action.strip()
        result = self.store.save_review(review)
        self.wake()
        return result

    def propose_conclusion(self, run_id, report, achieved, reason, evidence, *, candidate_attempt_id=None):
        run = self.running_study(run_id)
        if achieved and (interaction.state(run)["mode"] == "plan" or interaction.waiting(run)):
            raise ValueError("Discuss the plan or outstanding review with the user before concluding.")
        if reason not in COMPLETION_REASONS | CHECKPOINT_REASONS or not report.strip():
            raise ValueError("Explain the evidence and remaining directions for this checkpoint or completion.")
        evidence = self.resolved_attempt_ids(run_id, evidence)
        record = {"id": uuid4().hex, "report": report, "reason": reason, "evidence": evidence}
        if candidate_attempt_id:
            candidate = self.selection_candidate(run, candidate_attempt_id)
            record["selection"] = {"attempt_id": candidate["id"], "candidate": candidate["artifact"],
                                   "observation_id": candidate["observation"].get("id")}
        exhausted = (run.get("max_attempts") is not None
                     and len(self.store.list("attempt", run_id)) >= run["max_attempts"])
        budget_complete = exhausted and reason == "scope_complete"
        if not (achieved and reason in COMPLETION_REASONS and (run.get("completion_condition") or budget_complete)):
            self.put("run", run | {"checkpoint": record, "conclusion_proposal": None}, "research.checkpoint")
            return {"status": "checkpoint", "reason": reason, "study_status": "running"}

        tree = HypothesisTree(self.store, run)
        if any(item["status"] in ACTIVE for item in tree.attempts):
            raise ValueError("Wait until active experiments are resolved before proposing a conclusion.")
        if pending := tree.unreviewed():
            raise ValueError(f"Review each experiment with review_attempt before finishing: {', '.join(pending)}")
        if not evidence:
            raise ValueError("Cite the resolved attempts that support this conclusion.")
        cited = [tree.by_attempt[key] for key in evidence]
        evaluation = run["evaluation"]
        observational = (evaluation or {}).get("mode") == "observations"
        if observational:
            supported = any(observed_result(item) for item in cited)
            scope_complete = supported
        else:
            supported = any(measured_change(item) for item in cited)
            scope_complete = any((item.get("observation") or {}).get("score") is not None for item in cited)
        complete = (supported or reason == "scope_complete" and scope_complete) if evaluation else any(
            item["status"] == "completed" for item in cited)
        if not complete and not budget_complete:
            raise ValueError("Cite observations that establish the user's explicit completion condition.")
        self.put("run", run | {"conclusion_proposal": record | {"status": "completed"}},
                 "research.conclusion_proposed")
        return {"status": "proposed", "reason": reason}

    def selection_candidate(self, run, attempt_id):
        candidate = self.lookup("attempt", attempt_id)
        observation = candidate.get("observation") or {}
        observational = (run.get("evaluation") or {}).get("mode") == "observations"
        evaluated = (observed_result(candidate) if observational else
                     finite_number(observation.get("score")) and implementation_status(observation) != "failed")
        if (candidate["run_id"] != run["id"] or candidate["status"] != "completed" or not candidate.get("artifact")
                or not evaluated
                or observation.get("contract_id", run.get("evaluation_contract_id")) != run.get("evaluation_contract_id")):
            raise ValueError("Choose a saved candidate with a valid independent development result in this study.")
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
        selection = (run.get("conclusion") or run.get("checkpoint") or {}).get("selection") or {}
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

    async def history_commit(self, run_id, key, digest, **details):
        try:
            return await asyncio.to_thread(self.history.record, run_id, key, digest, **details)
        except OSError as exc:
            # A missing Git installation or a damaged secondary index must not lose the snapshot.
            self.notify(run_id, "history.unavailable", {"id": key, "error": str(exc)})
            return None

    async def code_parent(self, attempt):
        run_id, parent = attempt["run_id"], attempt.get("parent")
        previous = (self.lookup("attempt", parent).get("git_commit") if parent
                    else self.lookup("run", run_id).get("git_baseline"))
        if previous and self.history.available and self.history.repo.exists():
            return previous
        # Older studies have no Git records. Import only the actual starting snapshot.
        return await self.history_commit(run_id, parent or "baseline", attempt["base"])

    def resume_unsent(self, run, tree):
        """Never retry an unknown native session. A queued record predates any Executor call."""
        strategy = Strategy(tree)
        for item in tree.attempts:
            if item["status"] != "queued" or not item.get("dispatch_pending") or item["id"] in self.workers:
                continue
            item = self.store.get("attempt", item["id"])
            decision = strategy.decisions.get(item.get("decision_id"))
            current = strategy.decision_view(decision) if decision else {}
            if (item["user_revision"] != len(run.get("notes", [])) or not decision
                    or item.get("interaction_revision", 0) != interaction.state(run)["revision"]
                    or interaction.state(run)["mode"] == "plan" and not item.get("planning_research")
                    or item.get("decision_version") != decision["version"]
                    or item.get("direction_id") in strategy.replaced
                    or needs_attention(current)):
                self.put("attempt", item | {"status": "interrupted", "dispatch_pending": False,
                                             "error": "Not sent. Reconsider after directions or evidence changed."},
                         "attempt.interrupted")
                continue
            self.workers[item["id"]] = asyncio.create_task(self.execute(item))

    async def wait_for_input(self, run_id, active=(), timeout=None):
        waiter = self.waiting[run_id] = asyncio.get_running_loop().create_future()
        try:
            await asyncio.wait([*active, waiter], timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.waiting.pop(run_id).cancel()

    async def ensure_baseline(self, run):
        if (run["evaluation"] and "baseline_observation" not in run
                and interaction.state(run)["mode"] != "plan"):
            async with self.compute_pool(run).evaluation("baseline"):
                observation = await self.measure(run, run["baseline"], "baseline")
            observation.setdefault("id", f"obs-{run['id']}-baseline")
            observation.setdefault("contract_id", run["evaluation_contract_id"])
            self.put("run", self.lookup("run", run["id"]) | {"baseline_observation": observation},
                     "evaluation.baseline")

    async def coordinate(self, run_id):
        try:
            run = self.lookup("run", run_id)
            if not run.get("baseline"):
                run["baseline"] = await asyncio.to_thread(self.artifacts.save, self.project,
                                                           exclude=self.project / ".arbor")
            if run["evaluation"] and not run.get("evaluation_contract_id"):
                run["evaluation_contract_id"] = evaluation_contract_id(
                    run["evaluation"], self.artifacts.manifest(run["baseline"]))
            if not run.get("git_baseline") or not self.history.repo.exists():
                run["git_baseline"] = await self.history_commit(run_id, "baseline", run["baseline"])
            workspace = await self.workspaces.prepare(run_id, "coordinator", run["baseline"])
            start_state = {key: run[key] for key in ("baseline", "git_baseline", "evaluation_contract_id") if key in run}
            self.put("run", self.lookup("run", run_id) | start_state | {"status": "running"}, "run.running")
            while interaction.waiting(self.lookup("run", run_id)):
                await self.wait_for_input(run_id)
            await self.ensure_baseline(self.lookup("run", run_id))
            run = self.lookup("run", run_id)
            tree = HypothesisTree(self.store, run)
            if any(item.get("dispatch_pending") for item in tree.attempts):
                self.resume_unsent(run, tree)
                tree = HypothesisTree(self.store, run)
            previous = sorted((item for item in tree.attempts if item["status"] not in ACTIVE),
                              key=tree.observation_order)
            observed = {item["id"]: item.get("observation_revision") for item in previous}
            frontier = set(tree.frontier())
            notes = run["notes"]
            revision = interaction.state(run)["revision"]
            review_requested = None
            framing = needs_framing(run, tree)
            feed = self.feeds[run_id] = DecisionFeed()
            prompt = coordinator_prompt(run, previous[-12:], tree=tree, deciding=bool(previous or frontier),
                                        stagnation=self.record_stagnation(run, tree), feed=feed)
            decision_turn = bool(previous)
            proposal_to_review = None
            recovery_progress = None
            compaction = Compaction(self.store, run_id, self.notify)
            async with self.coordinator_session(run, workspace, prompt) as (session, result):
                while True:
                    compacted = getattr(result, "context_compacted", False)
                    if compacted:
                        feed.after_compaction()
                    can_compact = not compacted and result.stop_reason == "finished"
                    while True:
                        if feed.pending:
                            await asyncio.wait(feed.pending.copy())
                            continue
                        current = self.lookup("run", run_id)
                        cfg = interaction.state(current)
                        if current["status"] != "running" or result.stop_reason == "interrupted":
                            break
                        if interaction.waiting(current):
                            await self.wait_for_input(run_id)
                            continue
                        if current["evaluation"] and "baseline_observation" not in current and cfg["mode"] != "plan":
                            await self.ensure_baseline(current)
                            continue
                        attempts = self.store.list("attempt", run_id)
                        active = [self.workers[item["id"]] for item in attempts if item["id"] in self.workers]
                        fresh = [item for item in attempts
                                 if item["status"] not in ACTIVE and (
                                     item["id"] not in observed or observed[item["id"]] != item.get("observation_revision"))]
                        timeout = interaction.seconds_until_review(current, attempts)
                        changed = current["notes"] != notes or cfg["revision"] != revision
                        if not changed and timeout == 0 and review_requested == cfg.get("since"):
                            self.dialogue.fallback(current, attempts, result.text, "strategy")
                            review_requested = None
                            continue
                        if not changed and not fresh and not active and cfg["mode"] == "plan" and not cfg.get("questions"):
                            self.dialogue.fallback(current, attempts, result.text, "plan")
                            continue
                        if not active or fresh or changed or timeout == 0:
                            break
                        if can_compact:
                            can_compact = False
                            if await compaction.before_wait(session, notes):
                                feed.after_compaction()
                            # Re-read the database even for a no-op. Work may have finished while compacting.
                            continue
                        await self.wait_for_input(run_id, active, timeout)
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
                    new_directions = current["notes"] != notes or revision != cfg["revision"]
                    due = timeout == 0
                    if framing:
                        framing = False
                        if tree.solution_map.history and not (attempts or proposal or new_pending or new_directions or due):
                            result = await session.run(coordinator_prompt(current, [], tree=tree, deciding=False, feed=feed))
                            continue
                    if fresh or proposal and not decision_turn or new_pending and not proposal or new_directions or due:
                        frontier, notes = next_frontier, current["notes"]
                        revision = cfg["revision"]
                        review_requested = cfg.get("since") if due else None
                        recovery_progress = None
                        observed.update({item["id"]: item.get("observation_revision") for item in fresh})
                        decision_turn = True
                        # An explicit completion with up-to-date evidence can survive its review turn.
                        needs_review = proposal and (new_directions or not completion_covers(proposal, fresh))
                        proposal_to_review = proposal["id"] if needs_review else None
                        if fresh:
                            self.notify(run_id, "research.observations_delivered", {"attempt_ids": [item["id"] for item in fresh]})
                        delivered = [tree.by_attempt[item["id"]] for item in fresh]
                        prompt = coordinator_prompt(current, sorted(delivered, key=tree.observation_order), tree=tree,
                                                    deciding=True, stagnation=self.record_stagnation(current, tree),
                                                    review_required=bool(needs_review), feed=feed)
                        result = await session.run(prompt)
                        continue
                    if cfg.get("questions") and not proposal and not tree.unreviewed() and (
                            not next_frontier or recovery_progress is not None):
                        await self.wait_for_input(run_id, timeout=timeout)
                        continue
                    if proposal and proposal["id"] != proposal_to_review:
                        status = proposal["status"]
                        self.put("run", current | {"conclusion": proposal, "conclusion_proposal": None,
                                                   "status": status, "report": proposal["report"]}, "research.concluded")
                        self.notify(run_id, f"run.{status}", {"status": status})
                        return

                    # Ask for a decision after a map-only turn. A wording change alone is not new work.
                    progress = (len(attempts), len(current["notes"]), len(tree.unreviewed()),
                                len(tree.solution_map.fields), len(tree.solution_map.directions),
                                len(Strategy(tree).decisions))
                    if recovery_progress != progress:
                        recovery_progress = progress
                        result = await session.run(coordinator_prompt(
                            current, [], tree=tree, deciding=True, recovery=True, feed=feed))
                        continue
                    cause = ("Coordinatorの再判断で、次の作業も完了条件を満たす証拠も登録されませんでした。再開できます。"
                             if study_language(current) == "ja" else
                             "The Coordinator did not schedule more work or show that the study met its "
                             "completion criteria. You can resume the study.")
                    self.put("run", current | {"status": "incomplete", "report": result.text, "error": cause},
                             "run.incomplete")
                    return
        except asyncio.CancelledError:
            state = self.lookup("run", run_id)
            status = {"cancelling": "cancelled", "pausing": "paused"}.get(state["status"], "interrupted")
            self.put("run", state | {"status": status}, f"run.{status}")
            raise
        except Exception as exc:
            self.put("run", self.lookup("run", run_id) | {"status": "failed", "error": str(exc)}, "run.failed")
        finally:
            self.feeds.pop(run_id, None)
            await self.cancel_workers(run_id)
            self.compute_pools.pop(run_id, None)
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
        pool = self.compute_pool(self.lookup("run", run_id))
        try:
            if attempt.get("verification", {}).get("kind") != "reproduction" and attempt.get("workload") != "light":
                await pool.acquire(key)
            if self.lookup("run", run_id)["status"] != "running":
                return
            await self._execute(attempt, pool)
        finally:
            pool.release(key)
            self.workers.pop(key, None)

    @staticmethod
    def add_assignment_reason(attempt):
        context = attempt["context"]
        context["why_chosen"] = attempt.get("reason")
        if decision := attempt.get("decision"):
            context["decision"] = {k: decision[k] for k in (
                "id", "version", "horizon", "alternative", "reconsider_when", "references") if decision.get(k)}

    def prepare_executor(self, run_id, key):
        # Re-read after queueing, workspace setup and login. Retain the dispatch-time evidence.
        latest = self.lookup("run", run_id)
        attempt = self.attempt_detail(run_id, key)
        context = attempt["context"]
        context.pop("pending_history", None)
        context["prompt_version"] = PROMPT_VERSION
        context.update(directions.assignment(latest, key))
        if "in_flight" in context:
            context["in_flight"] = in_flight(HypothesisTree(self.store, latest), key)
        attempt["started_user_revision"] = len(latest["notes"])
        return attempt

    async def _execute(self, attempt, pool):
        key, run_id = attempt["id"], attempt["run_id"]
        result = attempt.copy()
        result.pop("dispatch_pending", None)
        stage = "workspace"
        persisted = False
        workspace = None
        try:
            result["git_base"] = await self.code_parent(attempt)
            run = self.lookup("run", run_id)
            if run["status"] != "running":
                raise asyncio.CancelledError
            self.put("attempt", result | {"status": "running"}, "attempt.running")
            if attempt.get("verification", {}).get("kind") == "reproduction":
                artifact = attempt["base"]
                result["execution_status"] = "completed"
                result["git_commit"] = result["git_base"]
                self.record_artifact(result, artifact)
            else:
                workspace = await self.workspaces.prepare(run_id, key, attempt["base"], commit=result["git_base"])
                if self.lookup("run", run_id)["status"] != "running":
                    raise asyncio.CancelledError
                stage = "executor"
                started = monotonic()
                try:
                    async with self.session(run, workspace, "executor", key) as session:
                        assignment = self.prepare_executor(run_id, key)
                        started_context = {"context": assignment["context"].copy(),
                                           "started_user_revision": assignment["started_user_revision"]}
                        result.update(started_context)
                        self.put("attempt", self.lookup("attempt", key) | started_context)
                        self.add_assignment_reason(assignment)
                        self.executor_feeds[key] = executor_feed.ExecutorFeed(assignment, assignment["context"])
                        try:
                            answer = await session.run(executor_prompt(assignment))
                        finally:
                            self.executor_feeds.pop(key, None)
                    execution = "completed" if answer.stop_reason == "finished" else answer.stop_reason
                    result.update(report=answer.text, execution_status=execution)
                    if attempt.get("provider") and getattr(answer, "model", None):
                        result["model"] = answer.model
                    if sections := executor_report(answer.text):
                        result["report_sections"] = sections
                except Exception as exc:
                    result.update(execution_status="failed", failure={"stage": stage, "error": str(exc)}, error=str(exc))
                finally:
                    pool.release(key)
                    result["executor_seconds"] = monotonic() - started
                stage = "snapshot"
                await self.save_candidate(result, workspace)
                await self.workspaces.release(workspace)
                workspace = None
            execution = result["execution_status"]
            result["status"] = execution if execution in {"interrupted", "failed"} else "completed"
            result["delivered"] = delivery(result)
            if run["evaluation"] and result["status"] == "completed" and result["delivered"] == "candidate":
                stage = "evaluation"
                if plan := self.attempt_detail(run_id, key).get("plan"):
                    # Do not let two different tests of identical code collapse into one observation.
                    intent = {k: v for k, v in plan["intent"].items() if k != "rationale"}
                    result["plan_fingerprint"] = sha256(json.dumps(intent, sort_keys=True).encode()).hexdigest()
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
                if workspace is not None and stage != "workspace" and not result.get("artifact"):
                    result["retained_workspace"] = str(workspace)
                if not persisted:
                    self.record_attempt(result)
                if result["status"] == "completed":
                    self.record_stagnation(self.lookup("run", run_id))
            finally:
                if workspace is not None:
                    if stage == "workspace" or self.lookup("attempt", key).get("artifact"):
                        await self.workspaces.release(workspace)
                    else:
                        self.workspaces.retained(workspace, "No durable snapshot was recorded.")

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
        async def persist():
            artifact = await asyncio.to_thread(self.artifacts.save, workspace)
            result["git_commit"] = await self.history_commit(
                result["run_id"], result["id"], artifact, parent=result.get("git_base"),
                title=result.get("title") or result["goal"])
            self.record_artifact(result, artifact)
            return artifact

        save = asyncio.create_task(persist())
        try:
            return await asyncio.shield(save)
        except asyncio.CancelledError:
            # Once started, finish recording the immutable artifact even when we skip its evaluation.
            outcome, = await asyncio.gather(save, return_exceptions=True)
            if isinstance(outcome, BaseException):
                result["snapshot_error"] = str(outcome)
            raise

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
        original = previous_evaluation(self.store, run, attempt)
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
        if reused:
            return await self._evaluate_attempt(run, attempt, reused=reused)
        async with self.compute_pool(run).evaluation(attempt["id"]):
            return await self._evaluate_attempt(run, attempt)

    async def _evaluate_attempt(self, run, attempt, *, reused=None):
        started = monotonic()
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
            try:
                observation = await self.measure(evaluation, attempt["artifact"], key)
            finally:
                attempt["evaluation_seconds"] = monotonic() - started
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
        workspace = await self.workspaces.prepare(run["id"], f"evaluate-{attempt_id}", digest)
        try:
            result = await evaluate_project(workspace, evaluation, observation_id, attempt_id,
                                            evaluation.get("timeout_seconds", 300))
        except SandboxError as exc:
            return identity | {"outcome": "execution_error", "score": None, "failure_kind": "evaluator_unavailable",
                               "error": str(exc)}
        finally:
            await self.workspaces.release(workspace)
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
            # Compare against what the Coordinator could have known when it chose this trial.
            best = (attempt.get("context") or {}).get("best_at_dispatch")
            if (best and attempt.get("candidate_changed") and not observation.get("reused_from")
                    and not observation.get("failure_kind") and implementation_status(observation) != "failed"):
                references["best_at_dispatch"] = {"id": best.get("observation_id"), "score": best["score"]}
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

    def remember_model(self, run_id, provider, name):
        """Pin the first native default separately for each provider, even across service restarts."""
        if not name or name.startswith("<"):
            return
        current = self.lookup("run", run_id)
        models = current.get("resolved_models", {})
        if provider not in models:
            self.put("run", current | {"resolved_models": models | {provider: name}}, "session.model_resolved")

    @asynccontextmanager
    async def session(self, run, workspace, role, attempt_id=None, resume_id=None):
        run_id = run["id"]
        key = attempt_id or run_id
        token = token_urlsafe(32)
        coordinator = role == "coordinator"
        registry = self.agents if coordinator else self.readers
        assignment = self.lookup("attempt", key) if attempt_id else {}
        provider = assignment.get("provider", run["provider"])
        overrides = AUTH_OVERRIDES[run["provider"]]
        if run.get("secondary"):
            overrides += AUTH_OVERRIDES[run["secondary"]["provider"]]
        env = dict.fromkeys(overrides, "")
        env["CLAUDECODE"] = ""
        # Keep uv's cache inside each workspace, as in development evaluation.
        env["UV_CACHE_DIR"] = str(workspace / ".uv-cache")
        system = COORDINATOR_PROMPT if coordinator else EXECUTOR_PROMPT
        if coordinator and run.get("max_attempts") is not None:
            system += DISPATCH_BUDGET
        if coordinator and run.get("secondary"):
            system += HYBRID_PROMPT
        if slots := run.get("compute_slots"):
            if coordinator:
                system += COMPUTE_COORDINATION.format(slots=slots)
            else:
                initial = "without" if assignment.get("workload") == "light" else "with"
                system += COMPUTE_EXECUTION.format(slots=slots, initial=initial)
        system += (f" Write all user-facing text in natural {LANGUAGES[study_language(run)]} unless the user "
                   "requests otherwise. This includes plans, consultations, titles, wiki pages and reports. "
                   "Preserve code, schema keys, enum values, commands and verbatim quotations.")
        # Resume may use a snapshot containing an older copy of Eevee itself.
        mcp = (sys.executable, "-I", "-m", "eevee.run_bridge", "agent" if coordinator else "reader",
               str(self.socket), token)
        permissions = session_permissions(run["provider"], provider, run.get("permissions") or {},
                                          secondary_mode=(run.get("secondary") or {}).get("permission_mode"))
        model = assignment.get("requested_model") or provider_model(run, provider)
        if not model and not coordinator and provider == run["provider"]:
            # Starting a fresh Executor can otherwise pick up a different CLI default mid-study.
            model = getattr(self.live.get(run_id), "model", None)
        options = SessionOptions(cli(provider), str(workspace), env, system, model, None, False, None,
                                 allowed_tools=COORDINATOR if coordinator else EXECUTOR_TOOLS,
                                 tool_timeout=120, persist=True, resume_id=resume_id, mcp_stdio=mcp,
                                 permissions=permissions)

        async def request(interaction):
            policy = permissions if provider != run["provider"] else None
            return await self.request(run_id, key, role, interaction, workspace, policy=policy)

        def remember_default(name):
            self.remember_model(run_id, provider, name)

        def activity(entry):
            self.store.record_activity(attempt_id, entry)

        def message(text):
            if attempt_id:
                activity({"kind": "message", "text": text})

        measured = MeteredSession(self.store, run_id, role, attempt_id, provider)
        events = SessionEvents(request, message,
                               lambda item: self.notify(run_id, "session.progress",
                                                        {"role": role, "item": item, "attempt_id": attempt_id}),
                               activity if attempt_id else None, measured.total,
                               model_resolved=remember_default if run.get("secondary") and not model else None)
        opener = self.opener or (open_codex if provider == "codex" else open_claude)
        registry[token] = run_id if coordinator else (run_id, attempt_id)
        try:
            async with opener(options, events) as session:
                self.live[key] = session
                measured.bind(session)
                kind = "run" if coordinator else "attempt"
                name = getattr(session, "model", None)
                if events.model_resolved and name:
                    events.model_resolved(name)
                connected = self.lookup(kind, key) | {"session_id": session.id}
                if attempt_id and run.get("secondary") and name:
                    connected["model"] = name
                self.put(kind, connected, "session.connected")
                yield measured
        finally:
            self.live.pop(key, None)
            registry.pop(token, None)

    async def request(self, run_id, key, role, interaction, workspace=None, *, policy=None):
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
        signature = approval_signature(interaction, workspace, policy if policy is not None else run.get("permissions") or {})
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
        preserve_queue = self.lookup("run", run_id)["status"] in ("pausing", "paused", "interrupted", "failed")
        for item in self.store.list("attempt", run_id):
            key = item["id"]
            if task := self.workers.get(key):
                if not task.cancelling():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.workers.pop(key, None)
            # Keep unsent work queued across a pause. Only a cancellation retires it.
            if not preserve_queue and item["status"] == "queued":
                current = self.lookup("attempt", key)
                if current["status"] == "queued":
                    self.put("attempt", current | {"status": "interrupted", "dispatch_pending": False},
                             "attempt.interrupted")

    async def control(self, run_id, action, *, permissions=None, model=None, compute_slots=None, secondary_mode=None):
        run = self.lookup("run", run_id)
        if action == "resume":
            if self.store.get("final", run_id):
                raise ValueError("This study froze its final candidate. Start a separate study to continue exploration.")
            if run_id in self.tasks or run["status"] not in {"paused", "interrupted", "incomplete", "failed", "completed"}:
                raise ValueError("The study cannot be resumed in its current state.")
            if permissions:
                run["permissions"] = permissions
            if compute_slots is not None:
                run["compute_slots"] = validate_slots(compute_slots)
                self.compute_pools.pop(run_id, None)
            if secondary_mode is not None and run.get("secondary"):
                run["secondary"] = secondary_config(run["provider"], run["secondary"] | {"permission_mode": secondary_mode})
            if model and not run.get("secondary"):
                run["model"] = model
            if run.get("conclusion") and not run.get("checkpoint"):
                run["checkpoint"] = run["conclusion"]
            self.put("run", run | {"status": "queued", "conclusion": None, "conclusion_proposal": None,
                                   "error": None}, "run.resuming")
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


def delivery(attempt):
    """Explicit submissions override the assignment. Never infer submission from a scout's edits."""
    if attempt["status"] != "completed":
        return "unconfirmed"
    if attempt.get("verification"):
        return "candidate"
    if attempt.get("routing_reason") == STRATEGY_REVIEW or attempt.get("planning_research"):
        return "report"
    outcome = (attempt.get("report_sections") or {}).get("submitted")
    if outcome in ("report", "candidate"):
        return outcome
    requested = attempt.get("deliverable")
    if requested == "auto":
        return "unconfirmed"
    if requested:
        return requested
    discovery = (not attempt.get("hypothesis_id")
                 and (attempt["context"].get("purpose") or "").strip().casefold() == "explore")
    return "report" if discovery or diagnostic_report(attempt) else "candidate"


def explicit_condition(condition, user_request):
    if condition is None:
        return None
    condition = condition.strip()
    if not condition or condition not in (user_request or ""):
        raise ValueError("Quote the user's explicit completion condition, or omit it for open-ended research.")
    return condition


def missing_session(error):
    message = str(error).casefold()
    return ("no rollout found" in message or "no conversation found" in message
            or any(resource in message and ("not found" in message or "does not exist" in message)
                   for resource in ("thread", "session", "conversation")))
