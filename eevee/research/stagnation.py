"""Find comparable stretches without a meaningful improvement."""

from collections import defaultdict
from hashlib import sha256

from ..evaluation.development import finite_number
from .store import encode
from .tree import measured_change


def candidates(tree):
    evaluation = tree.run.get("evaluation") or {}
    threshold = evaluation.get("minimum_improvement")
    contract = tree.run.get("evaluation_contract_id")
    if evaluation.get("mode") != "number" or not contract or not finite_number(threshold) or threshold < 0:
        return []

    observations = defaultdict(list)
    reconsidered = defaultdict(set)
    for attempt in sorted(tree.attempts, key=tree.observation_order):
        node = attempt.get("hypothesis_id", attempt["id"])
        scope = tree.direction(node)
        evidence = attempt.get("observation") or {}
        if (not attempt.get("verification") and not evidence.get("reused_from")
                and measured_change(attempt) and evidence.get("contract_id") == contract
                and finite_number(evidence.get("score"))):
            observations[scope].append(attempt)
        for attempt_id in attempt.get("based_on", ()):
            reconsidered[attempt_id].add(scope[1])

    tested_families = {family for _, family in observations}
    alternatives = [tree.node(key) for key, status in tree.frontier().items()
                    if status == "pending" and tree.direction(key)[1] not in tested_families]
    if not alternatives:
        return []

    baseline = tree.run.get("baseline_observation") or {}
    comparable_baseline = baseline if baseline.get("contract_id") == contract else {}
    direction = -1 if evaluation.get("direction") == "minimize" else 1
    notices = []
    for (branch, family), attempts in observations.items():
        if tree.pruning(branch):
            continue
        anchor, evidence = stalled_since(attempts, comparable_baseline, direction, threshold)
        node_ids = {item["hypothesis_id"] for item in evidence}
        if len(node_ids) < 2 or all(tree.pruning(key) for key in node_ids):
            continue
        if reconsidered[evidence[-1]["attempt_id"]] - {family}:
            continue
        fingerprint = sha256(encode([tree.root_id, contract, branch, family, anchor["id"]]).encode()).hexdigest()
        notices.append({"id": fingerprint, "run_id": tree.root_id, "branch_id": branch, "family": family,
                        "contract_id": contract, "minimum_improvement": threshold, "anchor": anchor,
                        "evidence": evidence, "alternatives": [
                            {"hypothesis_id": node["id"], "hypothesis": node["hypothesis"],
                             "mechanism": node.get("mechanism"), "expected_cost": node.get("expected_cost")}
                            for node in alternatives]})
    return notices


def stalled_since(attempts, baseline, direction, threshold):
    anchor = {"id": baseline.get("id") or "baseline", "score": baseline["score"]} if finite_number(
        baseline.get("score")) else None
    evidence = []
    seen = set()
    for attempt in attempts:
        artifact = attempt["artifact"]
        if artifact in seen:
            continue
        seen.add(artifact)
        observed = attempt["observation"]
        score = observed["score"]
        improvement = direction * (score - anchor["score"]) if anchor else None
        if improvement is not None and not finite_number(improvement):
            continue
        if improvement is None or improvement > threshold:
            anchor = {"id": observed.get("id") or attempt["id"], "score": score}
            evidence = []
        else:
            evidence.append({"attempt_id": attempt["id"], "observation_id": observed.get("id"),
                             "hypothesis_id": attempt.get("hypothesis_id", attempt["id"]),
                             "score": score, "improvement": improvement})
    return anchor, evidence
