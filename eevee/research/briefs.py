"""Small, expandable views for agent reads. Never modify the research records or selection inputs."""

from collections import Counter

from .context import evidence_digest, present
from .interaction import state as interaction_state
from .selection import improvement_progress
from .strategy import OPTION_PAGE_SIZE, needs_attention
from .tree import ACTIVE_ATTEMPTS


def trimmed(data):
    return {k: v for k, v in data.items() if v is not None and v != [] and v != {} and v != ""}


def progress(row):
    if not row:
        return None
    gains = row["improved_at"]
    return present(row, "best", "resolved_attempts", "attempts_since_improvement") | {
        "improvements": len(gains), "last_improvement": gains[-1] if gains else None}


def effort(row):
    return {k: n for k, n in row.items() if n and k != "work_seconds"}


def attention(row):
    """Preserve exactly which decisions, observations and pages need another look."""
    return trimmed(present(row, "id", "version", "direction", "reconsider_when", "new_results",
                           "changed_sources", "stale_pages"))


def knowledge(node):
    data = node["knowledge"]
    result = present(data, "observed_count", "observation_revision")
    if synthesis := data.get("synthesis"):
        result["synthesis"] = present(synthesis, "summary", "open_question", "has_new_observations")
    for key in ("best", "last_regression"):
        if ref := data.get(key):
            result[key] = present(ref, "attempt_id", "score")
    if outcomes := effort(data.get("outcomes", {})):
        result["outcomes"] = outcomes
    return result


def node_entry(node):
    row = present(node, "id", "parent_id", "status", "kind", "title", "direction_id", "mechanism_family",
                  "problem", "baseline_observation", "deferred", "replaced")
    if not row.get("title") and node.get("parent_id"):
        row["hypothesis"] = node["hypothesis"]
    if node.get("children"):
        row["child_count"] = len(node["children"])
    if node["knowledge"]["observed_count"] or node["knowledge"].get("synthesis") or not node.get("parent_id"):
        row["knowledge"] = knowledge(node)
    return row


def trial_entry(item):
    row = present(item, "id", "hypothesis_id", "parent", "status", "title", "goal", "provider",
                  "routing_reason", "delivered", "candidate_changed")
    if item.get("observation"):
        row["observation"] = present(item["observation"], "outcome", "score", "failure_kind")
    return row


def stall_signals(notices):
    """Keep every reference, with the full measurements and alternatives in the decision view."""
    return [present(n, "branch_id", "family", "minimum_improvement", "anchor") | {
        "attempt_ids": [a["attempt_id"] for a in n["evidence"]], "latest": n["evidence"][-1],
        "alternatives": [a["hypothesis_id"] for a in n["alternatives"]],
    } for n in notices]


def live(tree):
    """Check work in progress without fetching a tree, page bodies, command details or old reviews."""
    active = [a for a in tree.attempts if a["status"] in ACTIVE_ATTEMPTS]
    unreviewed = tree.unreviewed()
    latest = max((a for a in tree.attempts if a["status"] not in ACTIVE_ATTEMPTS),
                 key=tree.observation_order, default=None)
    history = tree.solution_map.history
    return {
        "run_id": tree.root_id, "status": tree.run["status"], "dispatches": len(tree.attempts),
        "strategy_version": history[-1]["change_id"] if history else None,
        "user_revision": len(tree.run.get("notes", [])),
        "interaction": interaction_state(tree.run),
        "active": [present(a, "id", "hypothesis_id", "status", "title", "provider", "routing_reason", "workload") |
                   {"plan_revision": (a.get("plan") or {}).get("revision", 0)} for a in active],
        "awaiting_approval": [a.get("subject") for a in tree.store.list("approval", tree.root_id)
                              if a["status"] == "pending"],
        "unreviewed": unreviewed, "progress": progress(improvement_progress(tree)),
        "last_observation": present(latest, "id", "observation_revision") if latest else None,
    }


def overview(state, offset):
    """Page branches and attempts independently with a common offset. Keep a global map and live IDs."""
    if type(offset) is not int or offset < 0:
        raise ValueError("Use a non-negative tree offset.")
    nodes, trials = state["hypotheses"], state["attempts"]
    strategy = state["strategy"]
    pages = state["wiki"]
    end = offset + 8
    totals = {"hypotheses": len(nodes), "attempts": len(trials), "pages": len(pages["index"])}
    index = pages | {"index": pages["index"][offset:end]}
    if page := index.get("page"):
        index["page"] = {k: v for k, v in page.items() if k not in
                         ("history", "hypotheses", "attempt_ids", "in_flight", "doubts")}
    directions = []
    for entry in strategy["directions"]:
        row = present(entry, "id", "branch_id")
        approach = entry.get("approach")
        if approach:
            row.update(present(approach, "name", "field_id"))
        else:
            row["question"] = entry["question"]
        directions.append(row | {"effort": effort(entry["effort"])})
    fields = [present(f, "id", "branch_id", "name") | {"effort": effort(f["effort"])} for f in strategy["fields"]]
    alerts = [attention(d) for d in strategy["decisions"] if needs_attention(d)]
    return {
        "run": present(state["run"], "id", "status", "goal", "user_request", "notes", "completion_condition",
                       "user_revision", "note_revisions", "reviewed_through", "pending_history", "interaction",
                       "max_attempts", "compute_slots", "evaluation_contract_id", "secondary"),
        "root_id": state["root_id"], "totals": totals, "offset": offset,
        "next_offset": end if end < max(totals.values()) else None,
        "statuses": dict(Counter(node["status"] for node in nodes)),
        "active_attempts": [a["id"] for a in trials if a["status"] in ACTIVE_ATTEMPTS],
        "hypotheses": [node_entry(node) for node in nodes[offset:end]],
        "attempts": [trial_entry(a) for a in trials[offset:end]],
        "strategy": present(strategy, "version", "evidence_through", "unconsidered", "proposal_count",
                            "decision_count", "unassigned") | {
            "fields": fields, "directions": directions, "decisions": alerts},
        "wiki": index, "approvals": state["approvals"], "stagnation": stall_signals(state["stagnation"]),
        "progress": progress(state["exploration"]["progress"]),
        "more": "Follow next_offset for nodes, trials and index. tree_read(view='decision') restores strategy, "
                "all open options and evidence alerts. Use view='wiki' with a page ID or detail=true for full records.",
    }


def plan_entry(row):
    return trimmed(present(row, "attempt_id", "hypothesis_id", "title", "status", "provider", "routing_reason",
                           "revision") | {"intent": present(row["intent"], "question", "mechanism", "test",
                                                           "learning", "conditions", "family", "framing",
                                                           "assumptions", "inputs")})


def decision_evidence(attempt):
    """Keep outcomes, uncertainty, comparisons and failure causes. The title line carries the trial ID."""
    data = evidence_digest(attempt)
    for key in ("artifact", "attempt_id", "status", "decision_id"):
        data.pop(key, None)
    plan = data.pop("plan", None)
    if data.get("review"):
        data["review"] = present(data["review"], "finding", "doubt", "next_action", "revision")
        # The Coordinator already examined the full result. Keep its interpretation and contrary evidence.
        if data.pop("screening_plan", None):
            data["screened"] = True
        if "comparisons" in data:
            data["comparisons"] = {k: present(c, "score", "effect", "improvement")
                                   for k, c in data["comparisons"].items()}
    elif plan and plan.get("intent"):
        # A plan is not evidence of the actual method. Preserve the intended contrast for review.
        data["plan"] = present(plan["intent"], "mechanism", "conditions", "test", "assumptions", "inputs")
    if data.get("verification"):
        data["verification"] = present(data["verification"], "kind", "reference_attempt_id", "contract_id")
    if data.get("execution_status") == attempt["status"]:
        data.pop("execution_status")
    if data.get("report") == data.get("error"):
        data.pop("report", None)
    if data.get("failure", {}).get("error") == data.get("error"):
        data.pop("error", None)
    for key in ("executor_seconds", "evaluation_seconds"):
        if key in data:
            data[key] = round(data[key], 2)
    return trimmed(data)


def strategy_brief(strategy, *, continuing):
    """Roll up allocation separately from the arguments so a new measurement doesn't resend both."""
    fields = [present(f, "id", "open_question", "next_question", "finding") for f in strategy["fields"]]
    directions = [present(d, "id", "question", "assumption") | {"effort": effort(d["effort"])}
                  for d in strategy["directions"]]
    decisions = []
    for d in strategy["decisions"]:
        if needs_attention(d):
            decisions.append(attention(d) | present(d, "choose", "reason", "alternative", "disposition"))
        elif not continuing:
            # The active Coordinator just authored these decisions. Restore their rationale after compaction.
            decisions.append(present(d, "id", "version", "direction", "choose", "reason", "disposition",
                                     "alternative", "reconsider_when"))
    return strategy | {"fields": fields, "directions": directions, "decisions": decisions,
                       "unassigned": effort(strategy["unassigned"])}


def related_entry(evidence):
    row = present(evidence, "attempt_id", "hypothesis_id", "status", "outcome", "score", "implementation_status",
                  "observation_revision", "evaluation_status", "evaluation_failure", "failure", "error", "summary",
                  "evaluation_error", "evaluation_duplicate", "delivered", "candidate_changed", "recovery",
                  "metric_count")
    if verification := evidence.get("verification"):
        row["verification"] = present(verification, "kind", "reference_attempt_id", "contract_id")
    if comparisons := evidence.get("comparisons"):
        row["effects"] = {name: c.get("effect") for name, c in comparisons.items() if c.get("effect")}
    if metrics := evidence.get("metrics"):
        row["metrics"] = metrics
    if checks := evidence.get("checks"):
        row["checks"] = {key: check["status"] for key, check in checks.items()}
    if review := evidence.get("review"):
        row.update(present(review, "finding", "doubt", "next_action"))
    elif sections := evidence.get("report_sections"):
        row.update(present(sections, "method", "limitations", "next_check"))
        if sections.get("outcome"):
            row["finding"] = sections["outcome"]
    elif evidence.get("report"):
        row["report"] = evidence["report"]
    return trimmed(row)


def comparison(result):
    """The comparison is already ranked. Share common evidence across hypotheses by its trial ID."""
    strategy = result["strategy"]
    result["strategy"] = present(strategy, "version", "evidence_through", "review_reasons", "most_used_starts",
                                 "untested_count", "direction_count", "proposal_count", "shared_assumptions",
                                 "decisions_to_revisit")
    result["strategy"]["decisions"] = [attention(d) for d in strategy["decisions"] if needs_attention(d)]
    result["parents"] = [node_entry(node) for node in result["parents"]]
    for row in result["hypotheses"]:
        # Keep arguments and experimental design intact. Don't embed an entire branch's history.
        row.pop("synthesis", None)  # Its current takeaway is in knowledge.synthesis.
        for key in ("children", "attempt_ids", "branch_history"):
            if len(row.get(key, [])) > OPTION_PAGE_SIZE:
                row[key + "_count"] = len(row.pop(key))
    result["progress"] = progress(result["progress"])
    result["stagnation"] = stall_signals(result["stagnation"])
    result["in_flight"] = [plan_entry(row) for row in result["in_flight"]]
    seen = set()
    for key, items in result["related_attempts"].items():
        rows = []
        for item in items:
            trial = item["attempt_id"]
            rows.append({"attempt_id": trial} if trial in seen else related_entry(item))
            seen.add(trial)
        result["related_attempts"][key] = rows
    result["more"] = ("Follow options.next_offset for all choices and candidate pages. Shared observations "
                      "appear once. Read hypothesis_evidence(attempt_id=...) before relying on an abbreviated "
                      "result. Pass hypothesis_ids for targeted comparisons, detail=true for complete records.")
    return result
