"""Project the research fields and approaches onto the same tree as their tests."""

from collections import defaultdict


def synopsis(record):
    """One reading of a page for the index, the Coordinator and the Executors."""
    if record.get("takeaway"):
        return record["takeaway"]
    text = record.get("latest_addition") or record.get("markdown") or record.get("summary") or ""
    return next((line.strip().lstrip("# ").strip()[:240] for line in text.splitlines()
                 if line.strip().lstrip("# ").strip()), "")


class SolutionMap:
    """The change log owns branch definitions. Stored tree annotations survive revisions."""

    def __init__(self, store, root_id, language):
        self.root_id = root_id
        self.language = language
        self.history = store.list("strategy_change", root_id)
        self.problem = None
        self.fields = {}
        self.directions = {}
        self.replaced = set()
        self._original_parents = {}
        self._annotations = {}
        self.pages = {}
        self.versions = {}
        self.page_versions = defaultdict(list)
        self.page_history = defaultdict(list)
        self.placements = {}
        self.refs = {}
        self.decisions = {}
        for change in self.history:
            version = change["change_id"]
            touched = set()
            if change.get("problem"):
                self.problem = change["problem"]
                touched.add(root_id)
            for field in change.get("fields", []):
                self.fields[field["id"]] = field
                touched.add(self.field_id(field["id"]))
            for direction in change.get("directions", []):
                self.directions[direction["id"]] = direction
                self.replaced.update(direction.get("replaces", []))
                if branch := self.branch_id(direction["id"]):
                    touched.add(branch)
            for entry in change.get("placements", []):
                self.placements[entry["id"]] = entry["direction"]
            for page in change.get("pages", []):
                node = page["node_id"]
                previous = self.pages.get(node, {})
                current = previous | page | change.get("page_stats", {}).get(node, {})
                self.pages[node] = current
                if page.get("markdown") or page.get("takeaway"):
                    current.pop("latest_addition", None)
                if page.get("markdown") and not page.get("takeaway"):
                    # A replacement without a new lead must never retain the superseded claim.
                    current.pop("takeaway", None)
                    old = previous.get("markdown")
                    if old and page["markdown"].startswith(old + "\n"):
                        current["latest_addition"] = page["markdown"][len(old):].strip()
                if (page.get("markdown") or page.get("takeaway")) and not page.get("confirmation"):
                    self.pages[node].pop("confirmation", None)
                touched.add(node)
            self.refs.update(change.get("page_refs", {}))
            for node in touched:
                self.versions[node] = version
                self.page_versions[node].append(version)
                self.page_history[node].append({
                    "version": version, "page": self.pages.get(node, {}),
                    "citations": self.refs.get(node, []),
                    "definition": self.definition(node)})
            for decision in change.get("decisions", []):
                self.decisions[decision["id"], version] = decision

    def definition(self, node):
        if node == self.root_id:
            return {"name": "課題" if self.language == "ja" else "Research question", "principle": self.problem}
        if node.startswith(self.root_id + ":field:"):
            return self.fields.get(node.removeprefix(self.root_id + ":field:"), {})
        return self.directions.get(node.removeprefix(self.root_id + ":approach:"), {})

    def attach_decision(self, attempt):
        decision = self.decisions.get((attempt.get("decision_id"), attempt.get("decision_version")))
        if decision:
            attempt.setdefault("reason", decision["reason"])

    def annotate(self, nodes):
        for node, versions in self.page_history.items():
            if node not in nodes:
                continue
            item = nodes[node]
            prior = item.get("synthesis")
            for record in versions:
                page = record["page"]
                if not (page.get("markdown") or page.get("takeaway")):
                    continue
                summary = {"summary": page.get("markdown") or page["takeaway"], "evidence": page.get("evidence", []),
                           "observation_revision": page.get("observation_revision", 0),
                           "observed_count": page.get("observed_count", 0),
                           "conditions": page.get("conditions"), "open_question": page.get("open_question")}
                summary.update(references=record["citations"], page_version=record["version"])
                summary.update({k: page[k] for k in ("takeaway", "latest_addition") if page.get(k)})
                if prior and prior != summary:
                    item.setdefault("synthesis_history", []).append(prior)
                prior = item["synthesis"] = summary

    def field_id(self, key):
        return f"{self.root_id}:field:{key}"

    def branch_id(self, key):
        if self.directions.get(key, {}).get("approach"):
            return f"{self.root_id}:approach:{key}"
        return None

    def for_storage(self, node):
        """A synthesis or a priority note must not freeze a temporary map placement."""
        if node.get("kind"):
            # Branch edits are priority notes. Never persist the reconstructed page and all its editions.
            original = self._annotations.get(node["id"], {})
            return original | {k: node[k] for k in ("id", "run_id", "kind", "parent_id", "branch_history") if k in node}
        if node["id"] in self._original_parents:
            return node | {"parent_id": self._original_parents[node["id"]]}
        return node

    def mount(self, nodes, direct):
        if self.problem:
            nodes[self.root_id]["problem"] = self.problem
        if not self.fields:
            return

        # Annotation creation order must not change the order of fields or approaches.
        self._annotations = {k: nodes.pop(k) for k in list(nodes) if nodes[k].get("kind")}

        def branch(key, parent, kind, title, description, **details):
            nodes[key] = self._annotations.get(key, {}) | {
                "id": key, "run_id": self.root_id, "parent_id": parent, "kind": kind,
                "title": title, "hypothesis": description, **details,
            }

        for key, field in self.fields.items():
            branch(self.field_id(key), self.root_id, "field", field["name"], field["relevance"], field_id=key)
        links = defaultdict(set)
        for key, row in self.directions.items():
            if not (approach := row.get("approach")):
                continue
            branch(self.branch_id(key), self.field_id(approach["field_id"]), "approach",
                   approach["name"], approach["principle"], direction_id=key,
                   field_id=approach["field_id"], replaced=key in self.replaced)
            if key not in self.replaced:
                for h in row["hypotheses"]:
                    links[h].add(key)

        # Legacy hypotheses can be linked after the fact. A direct delegation's code
        # parent need not be its conceptual parent. Never copy a trial into two branches.
        shared = f"{self.root_id}:shared"
        for key, node in list(nodes.items()):
            if key == self.root_id or node.get("kind"):
                continue
            delegate = any("hypothesis_id" not in t for t in direct.get(key, ()))
            assigned = self.placements.get(key)
            original = node["parent_id"]
            previous = nodes.get(original, {})
            if previous.get("kind") == "approach":
                node.setdefault("origin_id", None)
                node.setdefault("original_direction", previous["direction_id"])
                if not assigned and not previous.get("replaced"):
                    continue
            elif original not in (self.root_id, shared) and not delegate and not assigned:
                continue
            else:
                node.setdefault("origin_id", original if not delegate else None)
            self._original_parents[key] = original
            targets = links[key] or {t["direction_id"] for t in direct.get(key, ())
                                     if self.branch_id(t.get("direction_id"))}
            if assigned:
                targets = {assigned}
            targets = targets - self.replaced
            if len(targets) == 1:
                node["parent_id"] = self.branch_id(next(iter(targets)))
            else:
                if shared not in nodes:
                    if self.language == "ja":
                        branch(shared, self.root_id, "shared", "共通調査・未分類", "複数の分野にまたがる調査や、分類前の仮説")
                    else:
                        branch(shared, self.root_id, "shared", "Shared and unclassified",
                               "Cross-disciplinary research and hypotheses awaiting classification")
                node["parent_id"] = shared
