"""Small, reconstructible views of the study. Source records stay in the run store."""

import asyncio
from collections import Counter, defaultdict
from contextlib import contextmanager
from copy import deepcopy

from .tree import ACTIVE_ATTEMPTS, finding
from .strategy import Strategy
from .solution_map import synopsis


class DecisionFeed:
    """One in-memory cursor per continuous Coordinator conversation. Never gates a read."""

    def __init__(self):
        self.previous = {}
        self.restoring = False
        self.steered = set()
        self.pending = set()

    def after_compaction(self):
        """Native context changed, but the conversation and delivery receipts did not."""
        self.restoring = True
        # Refresh small, decision-critical sections. Keep the cursors for ordered
        # instructions, full plans and all map/branch entries, even outside previews.
        for key in ("contract", "baseline", "progress", "overview", "investment"):
            self.previous.pop(key, None)

    @contextmanager
    def delivery(self, revision):
        # A turn can end between sending a steer and receiving the native acknowledgement.
        receipt = asyncio.get_running_loop().create_future()
        self.pending.add(receipt)
        try:
            yield
            if revision is not None:
                self.steered.add(revision)
        finally:
            self.pending.remove(receipt)
            receipt.set_result(None)

    def changed(self, key, value):
        if key in self.previous and self.previous[key] == value:
            return False
        self.previous[key] = deepcopy(value)
        return True

    def changes(self, name, current, *, keep=()):
        previous = self.previous.get(name)
        self.previous[name] = deepcopy(current)
        if previous is None:
            return current
        delta = {}
        for key, value in current.items():
            old = previous.get(key)
            if key in keep:
                delta[key] = value
            elif old == value:
                continue
            elif key in {"page_findings", "open_hypotheses", "lower_priority"}:
                delta[key] = {k: value.get(k) for k in sorted(value.keys() | old.keys())
                              if value.get(k) != old.get(k)}
            elif key in {"fields", "directions", "decisions", "recent_submissions", "in_flight"}:
                identity = "attempt_id" if key in {"recent_submissions", "in_flight"} else "id"
                before = {row[identity]: row for row in old}
                after = {row[identity]: row for row in value}
                delta[key] = {"updated": [row for k, row in after.items() if row != before.get(k)]}
                if list(before) != list(after):
                    delta[key]["current_ids"] = list(after)
            else:
                delta[key] = value
        return delta


def present(data, *keys):
    return {key: data[key] for key in keys if data.get(key) is not None}


def reference(item):
    """Identify a finding without resending a report at every ancestor."""
    return present(item, "attempt_id", "hypothesis_id", "status", "outcome", "score", "evaluation_failure")


def compact_knowledge(node):
    knowledge = node["knowledge"]
    refs = {key: reference(knowledge[key]) if knowledge[key] else None for key in ("best", "last_regression")}
    refs["recent_findings"] = [reference(row) for row in knowledge["recent_findings"]]
    if synthesis := knowledge.get("synthesis"):
        refs["synthesis"] = {"summary": synopsis(synthesis),
                             **present(synthesis, "open_question", "has_new_observations", "previous_versions")}
    return knowledge | refs


def compact_node(node):
    return {**present(node, "id", "parent_id", "title", "hypothesis", "status", "children", "mechanism_family",
                      "attempt_ids", "deferred", "baseline", "baseline_observation", "kind", "field_id",
                      "direction_id", "replaced", "problem", "origin_id", "original_direction"),
            "knowledge": compact_knowledge(node)}


def compact_attempt(attempt):
    item = present(attempt, "id", "hypothesis_id", "title", "status", "execution_status",
                   "provider", "model", "requested_model", "routing_reason", "workload",
                   "candidate_changed", "executor_seconds", "evaluation_seconds", "recovery",
                   "decision_id", "decision_version", "direction_id", "deliverable", "delivered")
    if plan := attempt.get("plan"):
        item["plan"] = present(plan, "revision")
        if attempt["status"] in ACTIVE_ATTEMPTS:
            item["plan"].update(present(plan, "first_publication", "intent"))
    item["parent"] = attempt.get("parent")
    if not item.get("title"):
        item["goal"] = attempt.get("goal", "")
    if observation := attempt.get("observation"):
        item["observation"] = present(observation, "id", "outcome", "score", "failure_kind", "contract_id")
    return item


def evidence_digest(attempt):
    """Retain the review and result; full work, inputs and raw reports are available by ID."""
    data = finding(attempt)
    data.update(present(attempt, "provider", "routing_reason"))
    if attempt.get("error") and not data.get("failure"):
        data["error"] = attempt["error"]
    if plan := data.get("plan"):
        data["plan"] = present(plan, "revision", "intent")
    sections = data.pop("report_sections") or {}
    if data.get("review"):
        data.pop("report")
    elif sections:
        data.pop("report")
        data["report_sections"] = present(sections, "outcome", "limitations", "next_check", "screening_results",
                                           "method", "sources", "proposals", "submitted")
    return {k: v for k, v in data.items() if v is not None and v != {} and v != ""}


def study_overview(tree, *, with_questions=False, strategy=None):
    """Show breadth of investigation separately from the provenance of changed candidates."""
    families = defaultdict(Counter)
    roots = tree.children.get(tree.root_id, ())
    open_questions = []
    mapped = {}
    if tree.solution_map.fields:
        strategy = strategy or Strategy(tree).view()
        mapped = {f["branch_id"]: f for f in strategy["fields"]}
        mapped[tree.root_id + ":shared"] = {"effort": strategy["unassigned"]}
    for key in roots:
        node = tree.node(key)
        summary = node.get("synthesis") or {}
        if with_questions and (question := summary.get("open_question") or mapped.get(key, {}).get("open_question")):
            open_questions.append({"hypothesis_id": key, "question": question})
        family = node.get("mechanism_family") or node.get("title") or node.get("mechanism") or node["hypothesis"]
        row = families[family]
        row["branches"] += 1
        if key in mapped:
            effort = mapped[key]["effort"]
            row.update({k: v for k, v in effort.items() if k in ("attempts", "changed", "work_seconds")})
            if effort.get("in_flight"):
                row["running"] += effort["in_flight"]
        for child in tree.subtree(key):
            status = tree.local_status(child)
            if status in ("pending", "needs_retry"):
                row[status] += 1
            if key in mapped:
                continue
            for attempt in tree.direct[child]:
                row["attempts"] += 1
                if attempt["status"] in ACTIVE_ATTEMPTS:
                    row["running"] += 1
                row["work_seconds"] += (attempt.get("executor_seconds") or 0) + (attempt.get("evaluation_seconds") or 0)
                if attempt.get("candidate_changed"):
                    row["changed"] += 1
    for row in families.values():
        row["work_seconds"] = round(row["work_seconds"], 1)
    starts = Counter()
    for attempt in tree.submissions:
        source = attempt.get("parent")
        incumbent = (attempt.get("context") or {}).get("best_at_dispatch") or {}
        if tree.run.get("baseline") and attempt.get("base") == tree.run["baseline"]:
            starts["baseline"] += 1
        elif source and source == incumbent.get("attempt_id"):
            starts["best_at_dispatch"] += 1
        else:
            starts["other_or_unknown"] += 1
    overview = {"root_branches": len(roots), "families": dict(families), "changed_candidate_starts": dict(starts)}
    if with_questions:
        overview["open_questions"] = open_questions
    return overview
