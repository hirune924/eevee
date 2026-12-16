"""Evidence available at decision time and advisory comparisons of proposed work."""

from typing import Literal

from pydantic import BaseModel, Field

from ..evaluation.development import finite_number
from .tree import ACTIVE_ATTEMPTS, implementation_status, measured_change


Level = Literal["low", "medium", "high"]


class HypothesisEstimate(BaseModel):
    hypothesis_id: str
    impact: Level = Field(description="Direct gain over the best current approach on the user's objective.")
    confidence: Level = Field(description="Support for this improvement from observations under relevant conditions.")
    decision_value: Level | None = Field(default=None, description=(
        "How much the result could change subsequent investments or unlock a larger gain, "
        "given pending work and the user's remaining scope. Omit when unknown."))
    basis: str = Field(min_length=1, description=(
        "Evidence for the addressable gap and uncertainty. For decision value, what would you do "
        "differently after a positive versus a negative result?"))


def compare_estimates(rows, estimates):
    """Only flag dominance between estimates made on the same dimensions."""
    candidates = {row["id"] for row in rows}
    by_id = {}
    for data in estimates or ():
        estimate = HypothesisEstimate.model_validate(data)
        key = estimate.hypothesis_id
        if key not in candidates or key in by_id:
            raise ValueError("Estimate each compared hypothesis at most once, using its hypothesis ID.")
        by_id[key] = estimate

    levels = {"low": 0, "medium": 1, "high": 2}
    values = {}
    for key, item in by_id.items():
        value = (levels[item.impact], levels[item.confidence])
        # Missing decision value stays unknown, including estimates from older sessions.
        if item.decision_value is not None:
            value += (levels[item.decision_value],)
        values[key] = value
    stronger = {}
    for key, value in values.items():
        alternatives = [other for other, alternative in values.items()
                        if len(alternative) == len(value) and alternative != value
                        and all(a >= b for a, b in zip(alternative, value))]
        if alternatives:
            stronger[key] = alternatives
    return {
        "preferred": [key for key in by_id if key not in stronger],
        "stronger_alternatives": stronger,
        "unassessed": [row["id"] for row in rows if row["id"] not in by_id],
        "estimates": [item.model_dump(exclude_none=True) for item in by_id.values()],
    }


def investment_context(tree):
    """A live cross-branch view for the Coordinator, independent of map labels and score type."""
    active = [t for t in tree.attempts if t["status"] in ACTIVE_ATTEMPTS]
    pending = {r.get("subject") for r in tree.store.list("approval", tree.root_id)
               if r["status"] == "pending"} if active else set()
    context = {
        "awaiting_approval": [t["id"] for t in active if t["id"] in pending],
        "pending_research": [t["id"] for t in active if t.get("deliverable") == "report"
                             or (t.get("context") or {}).get("purpose") in {"explore", "diagnostic"}],
    }
    if (limit := tree.run.get("max_attempts")) is not None:
        context["dispatches_left"] = max(0, limit - len(tree.attempts))

    candidates = tree.submissions
    recent = []
    for t in candidates[-5:]:
        row = {"attempt_id": t["id"], "title": (t.get("title") or t.get("goal", ""))[:100]}
        if method := (t.get("report_sections") or {}).get("method"):
            row["reported_method"] = method[:200]
        if finding := (t.get("review") or {}).get("finding"):
            row["finding"] = finding[:160]
        recent.append(row)
    independent = sum(bool((t.get("context") or {}).get("independent")) for t in candidates)
    baseline = tree.run.get("baseline")
    starts = sum(t.get("base") == baseline for t in candidates) if baseline else 0
    questions = []
    if context.get("dispatches_left") == 0:
        questions.append("Which findings still need review before reporting this budget's results?")
    elif candidates and starts == len(candidates) and not independent:
        questions.append("Which design assumptions actually survived across submissions? Compare a solution "
                         "free to replace them with the best refinement. A shared start alone proves no overlap.")
    if context["pending_research"] and context.get("dispatches_left") != 0:
        questions.append("Would opposite research findings change this choice? Compare dispatching now with "
                         "keeping room to act on that evidence. Check blocked work before waiting.")
    return context | {
        "distinct_submissions": len(candidates),
        "from_baseline": starts, "independent_assignments_submitted": independent,
        "recent_submissions": recent, "questions": questions,
    }


def improvement_progress(tree):
    """Count all resolved attempts in completion order, tracking gains on the original metric only."""
    run = tree.run
    evaluation = run.get("evaluation") or {}
    baseline = run.get("baseline_observation") or {}
    contract = run.get("evaluation_contract_id")
    if (evaluation.get("mode") != "number" or not finite_number(baseline.get("score"))
            or baseline.get("contract_id", contract) != contract or baseline.get("failure_kind")
            or implementation_status(baseline) == "failed"):
        return None

    direction = -1 if evaluation.get("direction") == "minimize" else 1
    best = {"attempt_id": None, "score": baseline["score"], "observation_id": baseline.get("id")}
    resolved = 0
    gains = []
    seen = {run.get("baseline")}
    for attempt in sorted(tree.attempts, key=tree.observation_order):
        if attempt["status"] in ACTIVE_ATTEMPTS:
            continue
        resolved += 1
        observation = attempt.get("observation") or {}
        if (not measured_change(attempt) or observation.get("contract_id", contract) != contract
                or observation.get("failure_kind") or observation.get("reused_from")
                or not finite_number(observation["score"]) or attempt["artifact"] in seen):
            continue
        seen.add(attempt["artifact"])
        if direction * (observation["score"] - best["score"]) > 0:
            best = {"attempt_id": attempt["id"], "score": observation["score"], "observation_id": observation.get("id")}
            gains.append(resolved)
    return {"best": best, "resolved_attempts": resolved, "improved_at": gains,
            "attempts_since_improvement": resolved - (gains[-1] if gains else 0)}
