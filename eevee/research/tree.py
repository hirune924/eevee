"""Persistent hypotheses and an evidence view over the study's attempts."""

from collections import defaultdict
from functools import cached_property
from uuid import uuid4

from ..language import study_language
from . import evidence as sources
from .solution_map import SolutionMap


ACTIVE_ATTEMPTS = {"queued", "running"}
HYPOTHESIS_DETAILS = ("title", "assumptions", "mechanism", "mechanism_family", "failure_pattern",
                      "prediction", "implementation_check")
EVIDENCE_OUTCOMES = ("measured", "observed", "unassessed", "failed")


def evidence_outcome(attempt):
    observation = attempt.get("observation") or {}
    if observed_result(attempt):
        return "observed"
    if attempt["status"] == "failed" or implementation_status(observation) == "failed":
        return "failed"
    return "measured" if observation.get("score") is not None else "unassessed"


def implementation_status(observation):
    statuses = {check["status"] for check in (observation.get("checks") or {}).values()}
    if "failed" in statuses:
        return "failed"
    return "passed" if statuses == {"passed"} else "not_assessed"


def measured_change(attempt):
    return (attempt["status"] == "completed" and bool(attempt.get("artifact"))
            and attempt["artifact"] != attempt.get("base")
            and not (attempt.get("verification") or {}).get("evaluation")
            and (attempt.get("observation") or {}).get("score") is not None
            and implementation_status(attempt["observation"]) != "failed")


def observed_result(attempt):
    return (attempt["status"] == "completed"
            and (attempt.get("observation") or {}).get("outcome") == "observed")


def diagnostic_report(attempt):
    """A diagnostic or a screen without a selected change needs no repeat of the primary evaluation."""
    purpose = ((attempt.get("context") or {}).get("purpose") or "").strip().casefold()
    screened = attempt.get("screening_plan") and (attempt.get("report_sections") or {}).get("screening_results")
    return ((purpose in {"diagnostic", "explore"} or bool(screened)) and attempt["status"] == "completed"
            and not attempt.get("verification") and attempt.get("candidate_changed") is False
            and bool((attempt.get("report") or "").strip()) and not (attempt.get("observation") or {}).get("failure_kind"))


class HypothesisTree:
    def __init__(self, store, run):
        self.store, self.run = store, run
        self.root_id = run["id"]
        self.solution_map = SolutionMap(store, self.root_id, study_language(run))
        self.attempts = store.list("attempt", self.root_id)
        self.plans = defaultdict(list)
        for plan in store.list("experiment_plan", self.root_id):
            self.plans[plan["attempt_id"]].append(plan)
        reviews = {item["id"]: item for item in store.list("attempt_review", self.root_id)}
        for attempt in self.attempts:
            self.solution_map.attach_decision(attempt)
            if versions := self.plans.get(attempt["id"]):
                attempt["plan"] = versions[-1]
            review = reviews.get(attempt["id"])
            if review and review.get("observation_revision") == attempt.get("observation_revision"):
                attempt["review"] = review
        self.by_attempt = {item["id"]: item for item in self.attempts}
        self.attempt_order = {item["id"]: index for index, item in enumerate(self.attempts)}
        self.nodes = {self.root_id: {"id": self.root_id, "run_id": self.root_id, "parent_id": None,
                                     "hypothesis": run.get("user_request") or run.get("goal", ""),
                                     "baseline": run.get("baseline"),
                                     "baseline_observation": run.get("baseline_observation"),
                                     "evaluation_contract_id": run.get("evaluation_contract_id")}}
        self.nodes.update((item["id"], item) for item in store.list("hypothesis", self.root_id))
        self.direct = defaultdict(list)
        for attempt in self.attempts:
            node_id = attempt.get("hypothesis_id", attempt["id"])
            self.direct[node_id].append(attempt)
            if node_id not in self.nodes:
                # Legacy runs used the attempt itself as the node. Preserve its ID and ancestry.
                source = self.by_attempt.get(attempt.get("parent"), {})
                parent_id = source.get("hypothesis_id", source.get("id", self.root_id))
                self.nodes[node_id] = {
                    "id": node_id, "run_id": self.root_id, "parent_id": parent_id,
                    "hypothesis": attempt.get("goal", ""), "rationale": attempt.get("reason", ""), "test": "",
                    "based_on": attempt.get("based_on", []),
                }
        self.solution_map.mount(self.nodes, self.direct)
        self.solution_map.annotate(self.nodes)
        self.page_changes = {node: changes for node, refs in self.solution_map.refs.items()
                             if (changes := sources.changes(self, refs))}
        self.children = defaultdict(list)
        self.by_mechanism = defaultdict(set)
        for node_id, item in self.nodes.items():
            if item["parent_id"] is not None:
                self.children[item["parent_id"]].append(node_id)
            if mechanism := item.get("mechanism"):
                self.by_mechanism[mechanism.casefold()].add(node_id)

    def node(self, node_id):
        if node_id not in self.nodes:
            raise ValueError(f"Unknown hypothesis {node_id!r} in this study.")
        return self.nodes[node_id]

    def subtree(self, node_id):
        self.node(node_id)
        pending = [node_id]
        while pending:
            current = pending.pop()
            yield current
            pending.extend(reversed(self.children[current]))

    def ancestors(self, node_id):
        while node_id is not None:
            node = self.node(node_id)
            yield node
            node_id = node["parent_id"]

    def approach(self, node_id):
        return next((n for n in self.ancestors(node_id) if n.get("kind") == "approach"), None)

    def direction(self, node_id):
        chain = list(self.ancestors(node_id))
        branch = next((n for n in chain if n.get("kind") == "approach"), None)
        if branch is None:
            branch = chain[-2] if len(chain) > 1 else chain[0]
            if branch.get("kind") == "shared" and len(chain) > 2:
                branch = chain[-3]
        family = next((node["mechanism_family"] for node in chain if node.get("mechanism_family")),
                      branch.get("mechanism") or branch.get("direction_id") or branch["id"])
        return branch["id"], family.casefold()

    def observation_order(self, attempt):
        return attempt.get("observation_revision", 0), self.attempt_order[attempt["id"]]

    @cached_property
    def submissions(self):
        """Distinct candidate artifacts in completion order, regardless of evaluation type or success."""
        candidates = []
        seen = set()
        for attempt in sorted(self.attempts, key=self.observation_order):
            if attempt["status"] != "completed" or attempt.get("verification"):
                continue
            artifact = attempt.get("artifact")
            observation = attempt.get("observation") or {}
            if not artifact or artifact in seen or artifact == attempt.get("base") or observation.get("reused_from"):
                continue
            # A report can add diagnostic files. Legacy records may only have an observation.
            if attempt.get("delivered") != "candidate" and (attempt.get("delivered") or not observation):
                continue
            seen.add(artifact)
            candidates.append(attempt)
        return candidates

    def deferral(self, node_id):
        history = self.node(node_id).get("branch_history") or []
        if history and history[-1]["action"] in {"defer", "prune"}:
            return history[-1]
        return None

    def new_hypothesis(self, hypothesis, rationale, test, parent_id, based_on, *, details=None):
        parent_id = parent_id or self.root_id
        self.node(parent_id)
        if not all(value.strip() for value in (hypothesis, rationale, test)):
            raise ValueError("Describe the hypothesis, why it is worth testing, and the observation that would test it.")
        return {"id": uuid4().hex, "run_id": self.root_id, "parent_id": parent_id, "hypothesis": hypothesis.strip(),
                "rationale": rationale.strip(), "test": test.strip(), "based_on": based_on, **(details or {})}

    def related_attempts(self, node_id):
        node = self.node(node_id)
        ancestors = {ancestor["id"] for ancestor in self.ancestors(node_id)}
        if mechanism := node.get("mechanism"):
            ancestors.update(self.by_mechanism[mechanism.casefold()])
        return sorted((item for key in ancestors for item in self.direct[key]),
                      key=self.observation_order, reverse=True)

    def frontier(self):
        return {key: status for key in self.nodes if key != self.root_id
                and (status := self.local_status(key)) in {"pending", "needs_retry"}}

    def unreviewed(self):
        return [item["id"] for item in sorted(self.attempts, key=self.observation_order)
                if item["status"] not in ACTIVE_ATTEMPTS and not item.get("review")]

    def local_status(self, node_id):
        if kind := self.node(node_id).get("kind"):
            return kind
        attempts = self.direct[node_id]
        if any(item["status"] in ACTIVE_ATTEMPTS for item in attempts):
            return "running"
        reports = [a for a in attempts if a.get("delivered") == "report" and a["status"] == "completed"]
        attempts = [a for a in attempts if a.get("delivered") not in {"report", "unconfirmed"}]
        evaluation = self.run.get("evaluation")
        if any(observed_result(item) or diagnostic_report(item)
               or (measured_change(item) if evaluation else item["status"] == "completed")
               for item in attempts):
            return "tested"
        if reports:
            return "reported"
        return "needs_retry" if self.direct[node_id] else "pending"

    def score_key(self, attempt):
        score = attempt["observation"]["score"]
        return -score if (self.run.get("evaluation") or {}).get("direction") == "minimize" else score

    def starting_attempt(self, node_id):
        evaluation = self.run.get("evaluation")
        if evaluation and evaluation.get("mode") == "observations":
            return None
        for node in self.ancestors(node_id):
            attempts = self.direct[node["id"]]
            if evaluation:
                candidate = max((item for item in attempts if measured_change(item)), key=self.score_key, default=None)
            else:
                candidate = next((item for item in reversed(attempts)
                                  if item["status"] == "completed" and item.get("artifact")
                                  and item.get("delivered") not in {"report", "unconfirmed"}), None)
            if candidate:
                return candidate
        return None

    def summarize(self, node_id, summary, evidence, *, conditions=None, open_question=None):
        node = self.node(node_id)
        subtree = set(self.subtree(node_id))
        observed = [item for item in self.attempts
                    if item.get("hypothesis_id", item["id"]) in subtree and item["status"] not in ACTIVE_ATTEMPTS]
        if not summary.strip() or not evidence or not set(evidence).issubset({item["id"] for item in observed}):
            raise ValueError("Give a finding and cite resolved attempts from this hypothesis or its descendants.")
        synthesis = {"summary": summary.strip(), "evidence": evidence, "observed_count": len(observed),
                     "observation_revision": max((item.get("observation_revision", 0) for item in observed), default=0)}
        synthesis["references"] = sources.bind(self, [], evidence)
        if conditions:
            synthesis["conditions"] = conditions
        if open_question:
            synthesis["open_question"] = open_question
        history = node.get("synthesis_history") or []
        previous = node.get("synthesis")
        if previous == synthesis:
            return node
        return node | {"synthesis": synthesis, "synthesis_history": [*history, previous] if previous else history}

    def search(self, node_id=None, mechanism=None, outcome=None, before=None, limit=20):
        if outcome not in (*EVIDENCE_OUTCOMES, "regression", None):
            raise ValueError("Use measured, observed, unassessed, failed, or regression as an evidence outcome.")
        scope = self.node(node_id or self.root_id)
        subtree = set(self.subtree(scope["id"]))
        if mechanism:
            query = mechanism.strip().casefold()
            subtree = {key for key in subtree if query in self.direction(key)[1]
                       or query in (self.node(key).get("mechanism") or "").casefold()}
        ordered = sorted((item for item in self.attempts if item["status"] not in ACTIVE_ATTEMPTS),
                         key=self.observation_order, reverse=True)
        if before is not None:
            attempt = self.by_attempt.get(before)
            if not attempt or attempt["status"] in ACTIVE_ATTEMPTS:
                raise ValueError("Use a resolved attempt ID from this study as the evidence cursor.")
            cutoff = self.observation_order(attempt)
            ordered = [item for item in ordered if self.observation_order(item) < cutoff]
        matches = [item for item in ordered if item.get("hypothesis_id", item["id"]) in subtree
                   and (outcome is None or evidence_outcome(item) == outcome
                        or outcome == "regression" and is_regression(item))]
        page = matches[:limit]
        return {"observations": [finding(item) for item in page],
                "before": page[-1]["id"] if page and len(matches) > len(page) else None,
                "synthesis_history": [*scope.get("synthesis_history", []), scope["synthesis"]]
                if scope.get("synthesis") else []}

    def edit_branch(self, node_id, action, reason, evidence):
        node = self.node(node_id)
        if node_id == self.root_id or action not in {"defer", "reopen"} or not reason.strip():
            raise ValueError("Choose a hypothesis branch and give a reason for the priority change.")
        history = node.get("branch_history") or []
        if action == "reopen" and not self.deferral(node_id):
            raise ValueError("Choose the hypothesis where the deferral was recorded.")
        decision = {"action": action, "reason": reason.strip(), "evidence": evidence}
        return node | {"branch_history": [*history, decision]}

    def view(self, node_id=None, selected=None):
        anchor = node_id or self.root_id
        order = list(self.subtree(anchor))
        wanted = set(selected) if selected is not None else set(order)
        if not wanted.issubset(order):
            raise ValueError("Compare hypotheses in the requested branch and study.")
        aggregates = {}
        views = {}
        for key in reversed(order):
            node = self.nodes[key]
            local = [item for item in self.direct[key] if item["status"] not in ACTIVE_ATTEMPTS]
            children = [aggregates[child] for child in self.children[key]]
            counted = len(local) + sum(child["observed_count"] for child in children)
            counts = {kind: sum(evidence_outcome(item) == kind for item in local) +
                      sum(child["outcomes"][kind] for child in children) for kind in EVIDENCE_OUTCOMES}
            revision = max([0, *(item.get("observation_revision", 0) for item in local),
                            *(child["observation_revision"] for child in children)])
            scores = [item for item in local if measured_change(item)]
            best = max(scores + [child["best"] for child in children if child["best"]],
                       key=self.score_key, default=None)
            recent = sorted(local, key=self.observation_order)[-3:]
            recent.extend(item for child in children for item in child["recent"])
            recent = sorted(recent, key=self.observation_order)[-3:]
            negatives = [item for item in local if is_regression(item)]
            negatives.extend(child["last_regression"] for child in children if child["last_regression"])
            regression = max(negatives, key=self.observation_order, default=None)
            aggregates[key] = {"observed_count": counted, "outcomes": counts, "observation_revision": revision,
                               "best": best, "recent": recent, "last_regression": regression}
            if key not in wanted:
                continue
            status = "root" if key == self.root_id else self.local_status(key)
            knowledge = {
                "observed_count": counted, "outcomes": counts, "observation_revision": revision,
                "recent_findings": [finding(item) for item in recent],
                "best": finding(best) if best else None,
                "last_regression": finding(regression) if regression else None,
            }
            if synthesis := node.get("synthesis"):
                stale = (counted != synthesis["observed_count"] or revision != synthesis.get("observation_revision", revision)
                         or key in self.page_changes or bool(sources.changes(self, synthesis.get("references", []))))
                knowledge["synthesis"] = synthesis | {"has_new_observations": stale,
                                                     "previous_versions": len(node.get("synthesis_history", []))}
            public = {field: value for field, value in node.items() if field != "synthesis_history"}
            if self.solution_map.fields and not node.get("kind") and (branch := self.approach(key)):
                public.update(direction_id=branch["direction_id"], field_id=branch["field_id"])
            views[key] = public | {"status": status, "children": self.children[key], "deferred": self.deferral(key),
                                 "attempt_ids": [item["id"] for item in self.direct[key]], "knowledge": knowledge}
        return [views[key] for key in order if key in views]


def is_regression(attempt):
    observation = attempt.get("observation") or {}
    contrasts = observation.get("comparisons") or {}
    # Missing a stronger candidate on a different branch is not a regression on this branch.
    return (measured_change(attempt)
            and any(contrast.get("effect") == "worse" for key, contrast in contrasts.items()
                    if key != "best_at_dispatch"))


def recovery_status(attempt):
    observation = attempt.get("observation") or {}
    if attempt["status"] in {"unknown", "interrupted", "failed"} or observation.get("failure_kind"):
        return "saved_artifact_available" if attempt.get("artifact") else "no_saved_candidate"
    return None


def finding(attempt):
    observation = attempt.get("observation") or {}
    score = observation.get("score")
    artifact = attempt.get("artifact")
    return {
        "plan": attempt.get("plan"), "decision_id": attempt.get("decision_id"), "delivered": attempt.get("delivered"),
        "attempt_id": attempt["id"], "hypothesis_id": attempt.get("hypothesis_id", attempt["id"]),
        "status": attempt["status"], "execution_status": attempt.get("execution_status"),
        "observation_revision": attempt.get("observation_revision"),
        "outcome": observation.get("outcome"), "score": score,
        "evaluation_status": ("reused" if observation.get("reused_from") else "observed" if observed_result(attempt)
                              else "measured" if score is not None else "not_assessed"),
        "implementation_status": implementation_status(observation),
        "candidate_changed": artifact != attempt.get("base") if artifact else None,
        "artifact": artifact, "recovery": recovery_status(attempt),
        "failure": attempt.get("failure"),
        "evaluation_failure": observation.get("failure_kind"),
        "evaluation_duplicate": attempt.get("evaluation_duplicate"),
        "evaluation_error": (observation.get("error") or "")[:800],
        "comparisons": observation.get("comparisons", {}),
        "verification": attempt.get("verification"),
        "screening_plan": attempt.get("screening_plan"),
        "executor_seconds": attempt.get("executor_seconds"),
        "evaluation_seconds": attempt.get("evaluation_seconds"),
        "control_observation": observation.get("control_observation"),
        "metrics": observation.get("metrics", {}),
        "checks": observation.get("checks", {}),
        "summary": (observation.get("summary") or "")[:800],
        "report_sections": attempt.get("report_sections"),
        "review": attempt.get("review"),
        "report": (attempt.get("report") or attempt.get("error") or "")[:800],
    }
