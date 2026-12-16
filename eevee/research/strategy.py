"""Project a revisable research map from decisions, reports and actual attempts."""

from collections import Counter, defaultdict
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from . import evidence as sources
from .evidence import Citation
from .solution_map import synopsis
from .tree import ACTIVE_ATTEMPTS, implementation_status


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Deliverable = Literal["report", "candidate", "auto"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResearchField(Record):
    """A body of work, and why its problems or methods transfer to this task."""

    id: Text
    name: Text
    relevance: Text
    sources: list[Text] = Field(default_factory=list)
    open_question: Text | None = None


class Approach(Record):
    """A reusable way to solve a class of problems. Put specific tests below this branch."""

    field_id: Text
    name: Text
    principle: Text
    practices: list[Text] = Field(default_factory=list)


class Direction(Record):
    id: Text
    approach: Approach | None = None
    question: Text
    assumption: Text
    evidence: list[Text] = Field(default_factory=list)
    sources: list[Text] = Field(default_factory=list)
    hypotheses: list[Text] = Field(default_factory=list)
    replaces: list[Text] = Field(default_factory=list)


class ResearchDecision(Record):
    id: Text
    direction: Text | None = None
    choose: Text
    alternative: Text | None = None
    reason: Text
    reconsider_when: Text | None = None
    citations: list[Citation] = Field(default_factory=list)
    considered: list[Citation] = Field(default_factory=list)
    horizon: Text | None = None
    disposition: Literal["pursue", "combine", "defer"] = "pursue"
    evidence: list[Text] = Field(default_factory=list)
    depends_on: list[Text] = Field(default_factory=list)
    proposals: list[Text] = Field(default_factory=list)


class PageEdit(Record):
    """Rewrite the current explanation. Earlier editions and experiment details are retained separately."""

    node_id: Text
    takeaway: Text | None = Field(default=None, description=(
        "Current answer in one plain sentence for a newcomer. State the scope and uncertainty. "
        "Used on the map and in future decisions."))
    markdown: Text | None = None
    conditions: Text | None = None
    open_question: Text | None = None
    related: list[Text] | None = None
    evidence: list[Text] | None = None
    citations: list[Citation] | None = None
    confirmation: Text | None = Field(default=None, description="Reason for keeping the text after checking new evidence.")


class Placement(Record):
    """Reclassify a hypothesis or trial while keeping its original lineage."""

    id: Text
    direction: Text


class StrategyChange(Record):
    change_id: Text
    previous: Text | None = None
    evidence_through: int = Field(ge=0)
    problem: Text | None = Field(default=None, description="Problem class, objective, structure and key uncertainties")
    fields: list[ResearchField] = Field(default_factory=list)
    directions: list[Direction] = Field(default_factory=list)
    decisions: list[ResearchDecision] = Field(default_factory=list)
    pages: list[PageEdit] = Field(default_factory=list)
    placements: list[Placement] = Field(default_factory=list)


def proposals(attempt):
    for index, text in enumerate((attempt.get("report_sections") or {}).get("proposals", [])):
        yield {"id": f"{attempt['id']}:{attempt.get('observation_revision', 0)}:{index}",
               "attempt_id": attempt["id"], "proposal": text}


def _revision(attempt):
    return attempt.get("observation_revision") or 0


class Strategy:
    """Directions outlive individual hypotheses. No decisions inferred from missing history."""

    def __init__(self, tree):
        self.tree = tree
        self.map = tree.solution_map
        self.history = self.map.history
        self.version = self.history[-1]["change_id"] if self.history else None
        self.through = max(map(_revision, tree.attempts), default=0)
        self.directions = self.map.directions
        self.decisions = {}
        self.replaced = self.map.replaced
        self.proposals = {p["id"]: p for item in tree.attempts for p in proposals(item)}
        self.considered = set()
        self.read = defaultdict(dict)
        self.waiting = defaultdict(set)
        for change in self.history:
            for decision in change.get("decisions", []):
                self.considered.update(decision.get("proposals", []))
                key = decision["id"]
                self.waiting[key].update(decision.get("depends_on", []))
                for ref in change.get("decision_refs", {}).get(key, []):
                    self.read[key][sources.key(ref)] = ref
                self.decisions.pop(key, None)  # Latest decisions appear last, even after a revision.
                self.decisions[key] = {"direction": None, **decision,
                    "version": change["change_id"], "evidence_through": change["evidence_through"]}

    def validate(self, change):
        if change.previous != self.version:
            raise ValueError("The strategy has changed. Read tree_read and rebase this change.")
        if not (change.problem or change.fields or change.directions or change.decisions or change.pages or change.placements):
            raise ValueError("Provide a problem framing, research field, direction or decision.")
        if change.evidence_through and not any(_revision(t) == change.evidence_through for t in self.tree.attempts):
            raise ValueError("Use evidence_through from this study's strategy view.")
        for rows in (change.directions, change.decisions):
            if len({row.id for row in rows}) != len(rows):
                raise ValueError("Provide one revision per ID in a change.")
            for row in rows:
                for key in row.evidence:
                    self._check_evidence(key, change.evidence_through)
        fields = {f.id for f in change.fields}
        if len(fields) != len(change.fields):
            raise ValueError("Provide one revision per research field in a change.")
        fields.update(self.map.fields)
        replaced = self.replaced | {old for row in change.directions for old in row.replaces}
        available = (self.directions.keys() | {row.id for row in change.directions}) - replaced
        for row in change.directions:
            if row.approach and row.approach.field_id not in fields:
                raise ValueError("Register the approach's research field first or in the same change.")
            if self.map.branch_id(row.id) and not row.approach:
                raise ValueError("Keep the approach definition when revising a mapped direction.")
            if row.id not in available or not set(row.replaces).issubset(self.directions.keys() - self.replaced):
                raise ValueError("Replace only existing live directions with distinct IDs.")
            for key in row.hypotheses:
                if key == self.tree.root_id or self.tree.node(key).get("kind"):
                    raise ValueError("Link concrete hypotheses, not map branches.")
        for decision in change.decisions:
            if decision.direction and decision.direction not in available:
                raise ValueError("Choose a direction on this study's current map.")
            if decision.id in self.decisions and decision.direction != self.decisions[decision.id]["direction"]:
                raise ValueError("Use a new decision ID for a different direction.")
            if not set(decision.depends_on).issubset(self.tree.by_attempt):
                raise ValueError("Choose dependencies within this study.")
            for key in decision.proposals:
                if key not in self.proposals:
                    raise ValueError("Choose a proposal returned by a trial in this study.")
                self._check_evidence(self.proposals[key]["attempt_id"], change.evidence_through)

    def prepare(self, change):
        """Bind exact sources separately from the original change, preserving idempotent replay."""
        self.validate(change)
        through = change.evidence_through
        known = {self.tree.root_id, *self.map.versions}
        known.update(self.map.field_id(field.id) for field in change.fields)
        mapped = {key for key in self.directions if self.map.branch_id(key)} | {
            row.id for row in change.directions if row.approach}
        known.update(f"{self.tree.root_id}:approach:{key}" for key in mapped)
        retired = self.replaced | {old for row in change.directions for old in row.replaces}
        if len({p.id for p in change.placements}) != len(change.placements):
            raise ValueError("Choose one primary direction per item.")
        for placement in change.placements:
            if placement.direction not in mapped - retired:
                raise ValueError("Choose an active, mapped approach.")
            if placement.id not in self.tree.by_attempt:
                node = self.tree.node(placement.id)
                if node.get("kind") or node["id"] == self.tree.root_id:
                    raise ValueError("Reclassify a hypothesis or trial.")
        page_refs, decision_refs = {}, {}
        # A decision made with a new page in this transaction refers to that edition.
        publishing = {p.node_id: change.change_id for p in change.pages}
        publishing.update({self.map.field_id(f.id): change.change_id for f in change.fields})
        publishing.update({f"{self.tree.root_id}:approach:{d.id}": change.change_id
                           for d in change.directions if d.approach})
        if change.problem:
            publishing[self.tree.root_id] = change.change_id
        for row in change.directions:
            if row.evidence and row.approach:
                branch = f"{self.tree.root_id}:approach:{row.id}"
                if branch not in self.map.pages:
                    page_refs[branch] = sources.bind(self.tree, [], row.evidence)
        if len({p.node_id for p in change.pages}) != len(change.pages):
            raise ValueError("Edit each page once per change.")
        for page in change.pages:
            node = page.node_id
            if node not in known or not set(page.related or ()).issubset(known - {node}):
                raise ValueError("Use page IDs from the study's map.")
            if not (page.markdown or page.takeaway or page.confirmation or page.conditions or page.open_question or page.related is not None):
                raise ValueError("Provide the revised page or a reason for keeping it.")
            for target in page.evidence or ():
                self._check_evidence(target, through)
            previous = self.map.refs.get(node, [])
            if self.tree.page_changes.get(node) and not (page.markdown or page.takeaway or page.confirmation) and (
                    page.citations is not None or page.evidence is not None):
                raise ValueError("Revise the assessment or explain why it survives the changed evidence.")
            if page.citations is not None or page.evidence is not None:
                page_refs[node] = sources.bind(self.tree, page.citations or [], page.evidence or [],
                                               through=through, publishing=publishing)
            elif previous and (page.confirmation or page.markdown or page.takeaway):
                page_refs[node] = sources.bind(self.tree, [{"kind": r["kind"], "id": r["id"]}
                                                           for r in previous], through=through, publishing=publishing)
            if any(ref["kind"] == "page" and ref["id"] == node for ref in page_refs.get(node, [])):
                raise ValueError("A page cannot cite itself.")
        for d in change.decisions:
            reviewed = [*d.evidence, *(self.proposals[p]["attempt_id"] for p in d.proposals)]
            decision_refs[d.id] = sources.bind(self.tree, [*d.citations, *d.considered], reviewed,
                                               through=through, publishing=publishing)
        stats = {}
        if change.pages:
            for item in self.tree.view(selected=[p.node_id for p in change.pages if p.node_id in self.tree.nodes]):
                stats[item["id"]] = {k: item["knowledge"][k] for k in ("observed_count", "observation_revision")}
        return {"page_refs": page_refs, "decision_refs": decision_refs, "page_stats": stats}

    def _check_evidence(self, key, through):
        trial = self.tree.by_attempt.get(key)
        if not trial or trial["status"] in ACTIVE_ATTEMPTS or _revision(trial) > through:
            raise ValueError("Cite only resolved trials visible at this decision; use depends_on for pending work.")

    def assignment(self, decision_id, hypothesis_id=None, *, decision_version=None, direction_id=None):
        assignment = {}
        if decision_id is not None:
            decision = self.decisions.get(decision_id)
            if not decision or decision.get("direction") in self.replaced:
                raise ValueError("Choose a decision on the current research map.")
            if decision_version is not None and decision["version"] != decision_version:
                raise ValueError("Decision changed. Read its latest version before dispatch.")
            assignment.update(decision_id=decision_id, decision_version=decision["version"])
            direction_id = direction_id or decision.get("direction")
        elif decision_version is not None:
            raise ValueError("Specify decision_id with decision_version.")
        if hypothesis_id and (branch := self.tree.approach(hypothesis_id)):
            direction_id = direction_id or branch["direction_id"]
            if direction_id != branch["direction_id"]:
                assignment["primary_override"] = True
        if direction_id:
            if direction_id not in self.directions or direction_id in self.replaced:
                raise ValueError("Choose an active direction in this study.")
            assignment["direction_id"] = direction_id
        if assignment:
            assignment["strategy_version"] = self.version
        return assignment

    def decision_view(self, record):
        key = record["id"]
        refs = self.read[key]
        ready = [target for target in sorted(self.waiting[key])
                 if sources.current(self.tree, "observation", target) is not None
                 and ("observation", target) not in refs]
        changes = sources.changes(self.tree, refs.values())
        stale = [ref["id"] for ref in refs.values() if ref["kind"] == "page"
                 and self.tree.page_changes.get(ref["id"])]
        return record | {"new_results": ready, "changed_sources": changes, "stale_pages": stale,
                         "references": list(refs.values())}

    def view(self, *, detail=False, all_related=False):
        live = {k: v for k, v in self.directions.items() if k not in self.replaced}
        by_hypothesis = defaultdict(set)
        for key, row in live.items():
            for h in row["hypotheses"]:
                by_hypothesis[h].add(key)
        stats = defaultdict(Counter)
        starts = Counter(t.get("parent") or "baseline" for t in self.tree.submissions)
        evidence = defaultdict(list)
        for t in self.tree.attempts:
            node_id = t.get("hypothesis_id", t["id"])
            related = by_hypothesis[node_id]
            branch = self.tree.approach(node_id)
            inherited = branch["direction_id"] if branch else None
            if inherited:
                related = related | {inherited}
            primary = self.map.placements.get(t["id"])
            if not primary:
                primary = t.get("direction_id") if t.get("primary_override") else inherited or t.get("direction_id")
            if primary not in live:
                primary = None
            if not primary and len(related) == 1:
                primary = next(iter(related))
            for key in related | ({primary} if primary else set()):
                evidence[key].append(t["id"])
            counts = stats[primary]
            counts["attempts"] += 1
            if t.get("candidate_changed"):
                counts["changed"] += 1
            counts["work_seconds"] += (t.get("executor_seconds") or 0) + (t.get("evaluation_seconds") or 0)
            obs = t.get("observation") or {}
            if t["status"] in ACTIVE_ATTEMPTS:
                counts["in_flight"] += 1
            elif (t["status"] != "completed" or t.get("delivered") == "unconfirmed"
                  or obs.get("failure_kind") or implementation_status(obs) == "failed"):
                counts["unresolved"] += 1
            elif obs.get("reused_from"):
                counts["reused"] += 1
            elif obs.get("outcome") in {"measured", "observed", "passed", "failed"}:
                counts["evaluated"] += 1
            else:
                counts["reports"] += 1

        def direction(row):
            key = row["id"]
            counts = stats[key]
            counts["work_seconds"] = round(counts["work_seconds"], 1)
            summary = row if detail else {k: row[k] for k in ("id", "question", "assumption", "approach", "sources")
                                          if row.get(k)}
            ids = evidence[key]
            branch_id = self.map.branch_id(key)
            if question := self.map.pages.get(branch_id, {}).get("open_question"):
                summary = summary | {"question": question}
            return summary | {"branch_id": branch_id,
                              "effort": dict(counts), "related_count": len(ids),
                              "related_attempts": ids if detail or all_related else ids[-3:]}

        field_effort = defaultdict(Counter)
        for key, row in live.items():
            if approach := row.get("approach"):
                field_effort[approach["field_id"]].update(stats[key])
        fields = []
        for key, field in self.map.fields.items():
            efforts = field_effort[key]
            efforts["work_seconds"] = round(efforts["work_seconds"], 1)
            branch_id = self.map.field_id(key)
            entry = field | {"branch_id": branch_id, "effort": dict(efforts)}
            if question := self.map.pages.get(branch_id, {}).get("open_question"):
                entry["open_question"] = question
            fields.append(entry)

        decisions = []
        for record in self.decisions.values():
            row = self.decision_view(record)
            if record["direction"] not in self.replaced or needs_attention(row):
                decisions.append(row)
        pending = [p for key, p in self.proposals.items() if key not in self.considered]
        stats[None]["work_seconds"] = round(stats[None]["work_seconds"], 1)
        return {"version": self.version, "evidence_through": self.through,
                "problem": self.map.problem, "fields": fields,
                "directions": [direction(v) for v in live.values()], "decisions": decisions,
                "unconsidered": pending, "starts": dict(starts.most_common(None if detail else 5)),
                "unassigned": dict(stats[None]), **({"history": self.history} if detail else {})}


def needs_attention(decision):
    return bool(decision["new_results"] or decision["changed_sources"] or decision["stale_pages"])


def compact_strategy(view):
    """Don't replay every dispatch or implementation note on ordinary tree reads."""
    decisions = view["decisions"]
    latest = [d for d in decisions if needs_attention(d)]
    latest.extend(d for d in decisions[-6:] if not needs_attention(d))
    return view | {
        "decisions": latest, "decision_count": len(decisions),
        "proposal_count": len(view["unconsidered"]),
        "unconsidered": view["unconsidered"][-6:],
        "more": "Read hypothesis_compare options via next_offset, or tree_read(detail=true) for full history.",
        "directions": [d | {"approach": {k: v for k, v in d["approach"].items() if k != "practices"}}
                       if d.get("approach") else d for d in view["directions"]],
    }


OPTION_PAGE_SIZE = 12


def options(tree, rows, offset=0):
    """Compare possible investments without creating fictitious hypotheses or ranking studies by score."""
    if type(offset) is not int or offset < 0:
        raise ValueError("Use a non-negative option offset.")
    view = Strategy(tree).view()
    choices = []
    assumptions = defaultdict(list)
    for d in view["directions"]:
        assumptions[d["assumption"].strip().casefold()].append(d["id"])
    if independent_gap(tree) or any(len(group) > 1 for group in assumptions.values()):
        choices.append({"kind": "independent", "question": "What if the shared assumption is wrong?",
                        "assumptions": dict(assumptions)})
    for d in view["decisions"]:
        if needs_attention(d):
            choices.append({"kind": "reconsider", "decision_id": d["id"], "question": d.get("reconsider_when"),
                            "new_results": d["new_results"], "changes": d["changed_sources"],
                            "pages": d["stale_pages"]})
    for node, changes in tree.page_changes.items():
        choices.append({"kind": "check_page", "node_id": node, "changes": changes})
    for field in view["fields"]:
        question = field.get("open_question")
        if question or not field["effort"].get("attempts"):
            choices.append({"kind": "field", "node_id": field["branch_id"], "name": field["name"],
                            "question": question or field["relevance"], "effort": field["effort"]})
    for d in view["directions"]:
        choices.append({"kind": "approach", "direction_id": d["id"], "question": d["question"],
                        "assumption": d["assumption"], "effort": d["effort"]})
    choices.extend({"kind": "proposal", **p} for p in view["unconsidered"])
    choices.extend({"kind": "hypothesis", "node_id": row["id"], "question": row["hypothesis"]} for row in rows)
    for item in reversed(tree.attempts):
        if item["status"] in ACTIVE_ATTEMPTS:
            continue
        doubt = (item.get("review") or {}).get("doubt") or (item.get("report_sections") or {}).get("limitations")
        failure = item.get("error") or (item.get("observation") or {}).get("failure_kind")
        if doubt or failure or item["status"] != "completed":
            choices.append({"kind": "recheck", "attempt_id": item["id"], "doubt": doubt,
                            "failure": failure, "status": item["status"]})
    end = offset + OPTION_PAGE_SIZE
    return {"items": choices[offset:end], "total": len(choices), "by_kind": dict(Counter(c["kind"] for c in choices)),
            "next_offset": end if end < len(choices) else None,
            "outside_map": "Which other field, source, formulation or falsifying test could change the choice?"}


def decision_context(tree, *, full=False, view=None):
    """Leave routine previews expandable. Always surface decisions needing attention."""
    if view is None:
        view = Strategy(tree).view()
    decisions = view["decisions"]
    proposals = view["unconsidered"]
    pending = [x for x in decisions if needs_attention(x)]
    directions = view["directions"]
    untested = [row for row in directions if not row["effort"].get("evaluated")]
    neglected = [row for row in untested if not row["related_count"]]
    reasons = []
    fields = []
    by_field = defaultdict(dict)
    for row in directions:
        if approach := row.get("approach"):
            by_field[approach["field_id"]][row["id"]] = approach["name"]
    for item in view["fields"]:
        key = item["id"]
        field = {k: item[k] for k in ("id", "name", "effort", "open_question") if item.get(k)}
        field["approaches"] = by_field[key]
        if summary := tree.node(item["branch_id"]).get("synthesis"):
            field["finding"] = synopsis(summary)
            field["next_question"] = summary.get("open_question")
        fields.append(field)
    if not (view["problem"] and fields and by_field):
        reasons.append("Frame the problem and map relevant research fields and transferable approaches.")
    if missing := [f["name"] for f in fields if not f["approaches"]]:
        reasons.append("Fields still without approaches: " + ", ".join(missing))
    if fields and not any(f["sources"] for f in view["fields"]) and not any(d.get("sources") for d in directions):
        reasons.append("The map has no recorded sources. Check relevant work and distinguish conjectures.")
    if len(invested := [f for f in fields if f["effort"].get("attempts")]) == 1:
        reasons.append("Mapped work is concentrated in one field: " + invested[0]["name"] +
                       ". Compare a different problem formulation before further local changes.")
    if fields and view["unassigned"].get("attempts"):
        reasons.append("Check whether shared or unclassified work reveals an approach missing from the map.")
    if neglected:
        reasons.append("Directions without a linked investigation: " + ", ".join(row["id"] for row in neglected[:8]))
    if pending:
        reasons.append("New results have arrived for prior decisions. Revisit the assumptions and alternatives.")
    if tree.page_changes:
        reasons.append("Review changed evidence on the cited pages. Revise the text or confirm why it still holds.")
    if proposals:
        reasons.append("Independent proposals are awaiting consideration.")
    if directions and len({row["assumption"].casefold() for row in directions}) == 1:
        reasons.append("The recorded map rests on one assumption. Seek an independent counterexample.")
    shared = defaultdict(list)
    for d in directions:
        shared[d["assumption"].strip().casefold()].append(d["id"])
    if any(len(group) > 1 for group in shared.values()):
        reasons.append("Check common assumptions across approaches, including differently named fields.")
    findings = {}
    for key, page in tree.solution_map.pages.items():
        if lead := synopsis(page):
            findings[key] = lead
    preview = untested + [d for d in directions if d["effort"].get("evaluated")]
    recent = [d for d in reversed(decisions) if not needs_attention(d)]
    if not full:
        preview = preview[:8]
        recent = recent[:max(0, 6 - len(pending))]
    return {"version": view["version"], "evidence_through": view["evidence_through"],
            "problem": view["problem"], "fields": fields, "unassigned": view["unassigned"],
            "shared_assumptions": {key: group for key, group in shared.items() if len(group) > 1},
            "more": "Use hypothesis_compare(offset=...) to page through all investment options.",
            "direction_count": len(directions), "untested_count": len(untested),
            "directions": [{k: v for k, v in row.items() if k not in {"approach", "sources"}} for row in preview],
            "decisions": [{k: v for k, v in d.items() if k in {
                "id", "version", "direction", "choose", "reason", "alternative", "reconsider_when",
                "disposition", "new_results", "changed_sources", "stale_pages"}}
                for d in pending + recent],
            "changed_pages": tree.page_changes, "page_findings": findings,
            "decisions_to_revisit": len(pending), "unconsidered": proposals if full else proposals[-6:],
            "proposal_count": len(proposals), "most_used_starts": view["starts"], "review_reasons": reasons}


def independent_gap(tree):
    """Identify an uncovered perspective, never a score threshold or a trial quota."""
    limit = tree.run.get("max_attempts")
    if tree.run["status"] != "running" or (limit is not None and len(tree.attempts) >= limit):
        return None
    if tree.run.get("completion_condition") and limit is None:
        return None
    strategy = Strategy(tree)
    directions = [row for key, row in strategy.directions.items() if key not in strategy.replaced]
    if not directions:
        return None
    if strategy.map.fields:
        invested = [f["id"] for f in strategy.view()["fields"] if f["effort"].get("attempts")]
        if len(invested) != 1:
            return None
        focus = "field:" + invested[0]
    else:
        assumptions = {row["assumption"].casefold() for row in directions}
        if len(assumptions) != 1 or any(d["disposition"] == "defer" for d in strategy.decisions.values()
                                        if d["direction"] not in strategy.replaced):
            return None
        focus = next(iter(assumptions))
    key = "independent:" + sha256(focus.encode()).hexdigest()
    for item in tree.attempts:
        if item["status"] in ACTIVE_ATTEMPTS or item.get("request_id") == key:
            return None
        context = item.get("context") or {}
        if (context.get("purpose") == "explore" and item["status"] == "completed"
                and not (item.get("request_id") or "").startswith("independent:")):
            if not strategy.map.fields:
                return None
            # A study-wide scout that already saw this concentration covers the same question.
            seen = (context.get("strategy") or {}).get("fields", [])
            if not item.get("direction_id") and [f["id"] for f in seen if f["effort"].get("attempts")] == invested:
                return None
    return key
