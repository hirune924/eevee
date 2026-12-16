"""Compare recorded questions and identify identical development evaluations."""

from collections import defaultdict
from hashlib import sha256
from unicodedata import normalize

from ..evaluation.development import finite_number
from .selection import improvement_progress
from .store import encode
from .tree import implementation_status, measured_change, observed_result


def wording(text):
    return " ".join(normalize("NFKC", text or "").casefold().split())


def question(node):
    fields = [(node.get(field) or "").strip() for field in ("test", "implementation_check")]
    return fields if any(fields) else []


def evaluation_question(attempt):
    hypothesis = (attempt.get("context") or {}).get("hypothesis") or {}
    fields = question(hypothesis) or [(attempt.get("goal") or "").strip()]
    if plan := attempt.get("plan_fingerprint"):
        fields.append(plan)
    return fields


def question_hint(node):
    return tuple(wording(field) for field in question(node))


def evaluation_key(run, attempt):
    return sha256(encode([run["id"], attempt["artifact"], run["evaluation_contract_id"],
                          evaluation_question(attempt)]).encode()).hexdigest()


def previous_evaluation(store, run, attempt):
    """Use the original independent result, including from runs saved before reuse was added."""
    identity = evaluation_question(attempt)
    if not any(identity) or not run.get("evaluation_contract_id"):
        return None
    for earlier in store.attempts_with_artifact(run["id"], attempt["artifact"], run["evaluation_contract_id"]):
        observation = earlier["observation"]
        valid = (observed_result(earlier) or
                 observation.get("outcome") in {"measured", "passed", "failed"} and finite_number(observation.get("score"))
                 and implementation_status(observation) != "failed")
        if (earlier["id"] != attempt["id"] and earlier["status"] == "completed" and not earlier.get("verification")
                and not observation.get("reused_from") and observation.get("id") and not observation.get("failure_kind")
                and valid and evaluation_question(earlier) == identity):
            return earlier
    return None


def overlap_hints(tree, rows):
    by_question = defaultdict(list)
    by_mechanism = defaultdict(list)
    by_family = defaultdict(list)
    for node in tree.nodes.values():
        if node["id"] == tree.root_id or node.get("kind"):
            continue
        if check := question_hint(node):
            by_question[check].append(node["id"])
        if mechanism := wording(node.get("mechanism")):
            by_mechanism[mechanism].append(node["id"])
        by_family[tree.direction(node["id"])[1]].append(node["id"])

    result = {}
    for node in rows:
        key = node["id"]
        if key == tree.root_id or node.get("kind"):
            continue
        related = {}
        groups = (("same_check", by_question.get(question_hint(node), [])),
                  ("same_mechanism", by_mechanism.get(wording(node.get("mechanism")), [])),
                  ("same_family", by_family[tree.direction(key)[1]]))
        for relation, matches in groups:
            # Return a short preview for comparison; the tree and its evidence remain searchable.
            for other in reversed(matches[-5:]):
                if other != key and other not in related:
                    status = tree.local_status(other)
                    related[other] = {"hypothesis_id": other, "hypothesis": tree.node(other)["hypothesis"],
                                      "status": status, "relation": relation}
        if related:
            result[key] = list(related.values())[:4]
    return result


def exploration_counts(tree):
    measured = [row for row in tree.attempts if row.get("observation")]
    reused = [row for row in measured if row["observation"].get("reused_from")]
    families = defaultdict(set)
    seen = set()
    for row in sorted(measured, key=tree.observation_order):
        if (measured_change(row) and row["artifact"] not in seen
                and not row.get("verification") and not row["observation"].get("reused_from")):
            family = tree.direction(row.get("hypothesis_id", row["id"]))[1]
            families[family].add(row["artifact"])
            seen.add(row["artifact"])
    return {
        "progress": improvement_progress(tree),
        "evaluations_recorded": len(measured) - len(reused),
        "reused_evaluations": len(reused),
        "same_evaluation_measured_again": sum(
            (row.get("evaluation_duplicate") or {}).get("status") == "measured_again" for row in measured),
        "verification_attempts": sum(bool(row.get("verification")) for row in measured),
        "primary_artifacts_per_family": {key: len(artifacts) for key, artifacts in families.items()},
    }
