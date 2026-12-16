"""Live experiment intentions. Similarity is for retrieval, never an execution gate."""

import re
from collections import Counter
from math import log, sqrt

from pydantic import BaseModel, ConfigDict, model_validator

from .overlap import wording
from .tree import ACTIVE_ATTEMPTS


class ExperimentPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, str_min_length=1)
    question: str | None = None
    mechanism: str | None = None
    test: str | None = None
    learning: str | None = None
    framing: str | None = None
    search_terms: list[str] | None = None
    assumptions: str | None = None
    inputs: str | None = None
    conditions: str | None = None
    family: str | None = None
    rationale: str | None = None


    @model_validator(mode="after")
    def has_intent(self):
        if not (self.mechanism or self.test or self.framing):
            raise ValueError("Give a mechanism, a test or an independent problem framing.")
        return self


def describe(attempt):
    """Older trials and work not yet announced are searchable by their assignment."""
    if plan := attempt.get("plan"):
        return plan["intent"]
    context = attempt.get("context") or {}
    hypothesis = context.get("hypothesis") or {}
    return {k: v for k, v in {
        "question": hypothesis.get("hypothesis") or attempt.get("goal"),
        "mechanism": hypothesis.get("mechanism") or (attempt.get("report_sections") or {}).get("method"),
        "test": hypothesis.get("test"), "assumptions": hypothesis.get("assumptions"),
        "family": hypothesis.get("mechanism_family"), "learning": hypothesis.get("prediction"),
    }.items() if v}


def brief(attempt):
    plan = attempt.get("plan") or {}
    return {
        **{k: attempt[k] for k in ("provider", "routing_reason") if k in attempt},
        "attempt_id": attempt["id"], "hypothesis_id": attempt.get("hypothesis_id", attempt["id"]),
        "title": attempt.get("title"), "status": attempt["status"], "parent": attempt.get("parent"),
        "revision": plan.get("revision", 0), "first_publication": plan.get("first_publication"),
        "intent": {k: v[:280] for k, v in describe(attempt).items()},
    }


def in_flight(tree, exclude=None):
    return [brief(a) for a in tree.attempts if a["id"] != exclude and a["status"] in ACTIVE_ATTEMPTS]


def _terms(value):
    # Preserve numbers, identifiers and negation. Character pairs work without a
    # language-specific tokenizer, word overlap tolerates English word reordering.
    parts = re.findall(r"[a-z0-9_]+|[^\W_a-z0-9]+", wording(value))
    return {token for part in parts for token in (
        [part] if part.isascii() or len(part) < 2 else [part[i:i+2] for i in range(len(part)-1)]
    )}


def _vocabulary(intent):
    terms = set()
    for field, text in intent.items():
        if field == "rationale":
            continue
        if isinstance(text, list):
            text = " ".join(text)
        terms.update(_terms(text))
        # Preserve longer phrases spanning identifiers and digits as well.
        for chunk in re.findall(r"\w+", wording(text)):
            terms.update(chunk[i:i+3] for i in range(len(chunk) - 2))
    return terms


def _neighbours(intents, query):
    """Cross-field, corpus-weighted retrieval. Downweight common evaluation boilerplate."""
    vocabulary = {key: _vocabulary(intent) for key, intent in intents.items()}
    counts = Counter(term for terms in vocabulary.values() for term in terms)
    weights = {term: (1 + log(len(intents) / count)) ** 2 for term, count in counts.items()}
    source = vocabulary[query]
    source_weight = sum(weights[t] for t in source)
    for key, terms in vocabulary.items():
        if key == query:
            continue
        shared = source & terms
        denom = sqrt(source_weight * sum(weights[t] for t in terms))
        similarity = sum(weights[t] for t in shared) / denom if denom else 0
        yield key, similarity, len(shared)


def _related(left, right, similarity, shared):
    same, close, different = [], [], []
    for key in ("mechanism", "test", "family", "question", "inputs", "conditions", "assumptions", "learning"):
        if not left.get(key) or not right.get(key):
            continue
        x, y = wording(left[key]), wording(right[key])
        if x == y:
            same.append(key)
            continue
        different.append(key)
        a, b = _terms(x), _terms(y)
        if a and b and 2 * len(a & b) / (len(a) + len(b)) >= .5:
            close.append(key)
    signals = set(same + close)
    if (not signals.intersection({"mechanism", "test", "family", "question"}) and len(signals) < 2
            and not (shared >= 4 and similarity >= .08)):
        return None
    rank = (len(set(same) & {"mechanism", "test"}), len(same), similarity)
    return rank, {"same_fields": same, "similar_fields": close, "different_fields": different,
                  "lexical_similarity": round(similarity, 3)}


def matches(tree, attempt):
    """Return likely peers, including past failures and changed conditions."""
    intents = {other["id"]: describe(other) for other in tree.attempts}
    intent = intents[attempt["id"]]
    # A detailed protocol can bury a shared idea. Retrieve by focus and short title too.
    focus = {key: {k: v for k, v in data.items() if k in ("question", "mechanism")}
             for key, data in intents.items()}
    titles = {item["id"]: {"title": item.get("title") or ""} for item in tree.attempts}
    # A prior Executor can discover and implement a different approach mid-trial.
    # Keep the report distinct from the original intent when presenting the match.
    methods = {item["id"]: (item.get("report_sections") or {}).get("method") for item in tree.attempts}
    actual = {key: {"method": methods[key] or data.get("mechanism", "")} for key, data in intents.items()}
    nearest = {}
    for fields in (intents, focus, titles, actual):
        for key, score, common in _neighbours(fields, attempt["id"]):
            if common >= 4:
                nearest[key] = max(nearest.get(key, (0, 0)), (score, common))
    ranked = []
    for key in intents:
        if key == attempt["id"]:
            continue
        similarity, shared = nearest.get(key, (0, 0))
        other = tree.by_attempt[key]
        relation = _related(intent, intents[key], similarity, shared)
        if not relation:
            continue
        rank, reasons = relation
        obs = other.get("observation") or {}
        review = other.get("review") or {}
        result = review.get("finding") or (other.get("report_sections") or {}).get("outcome") or other.get("error")
        row = brief(other) | reasons | {
            "same_start": bool(other.get("base") and other["base"] == attempt.get("base")),
            "same_contract": bool((other.get("context") or {}).get("evaluation_contract_id"))
                             and (other.get("context") or {}).get("evaluation_contract_id") ==
                             (attempt.get("context") or {}).get("evaluation_contract_id"),
            "actual_method": (methods[key] or "")[:400],
            "outcome": obs.get("outcome"), "score": obs.get("score"), "finding": (result or "")[:400],
            "doubt": (review.get("doubt") or "")[:240],
        }
        ranked.append(((other["status"] in ACTIVE_ATTEMPTS, *rank, tree.attempt_order[other["id"]]), row))
    return [row for _, row in sorted(ranked, key=lambda pair: pair[0], reverse=True)]


def board(tree, attempt_id=None, *, include_history=False, offset=0):
    if type(offset) is not int or offset < 0:
        raise ValueError("Use a nonnegative plan offset.")
    data = {"in_flight": in_flight(tree, attempt_id)}
    if attempt_id is None:
        return data
    if attempt_id not in tree.by_attempt:
        raise ValueError("Choose a trial in this study.")
    attempt = tree.by_attempt[attempt_id]
    peers = matches(tree, attempt)
    # Limit only the response size. Every result is reachable via the cursor.
    end = offset + 12
    data.update(plan=attempt.get("plan"), matches=peers[offset:end], total_matches=len(peers),
                next_offset=end if end < len(peers) else None)
    if include_history:
        data["history"] = tree.plans.get(attempt_id, [])
    return data
