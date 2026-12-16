"""Read-only index and focused research pages from the same map used for selection."""

from collections import Counter

from .tree import ACTIVE_ATTEMPTS
from .solution_map import synopsis


def wiki(tree, strategy, selected=None, *, history=False):
    """One stable address for each page. Do not load past evidence into the index."""
    mapping = tree.solution_map
    root = tree.root_id
    rows = {row["branch_id"]: row for group in ("fields", "directions")
            for row in strategy[group] if row.get("branch_id")}
    total = Counter(strategy["unassigned"])
    for row in strategy["directions"]:
        total.update(row["effort"])
    index = []
    pages = {root, *mapping.versions}
    for node in tree.nodes.values():
        key = node["id"]
        if key not in pages:
            continue
        row = rows.get(key, {})
        page = mapping.pages.get(key, {})
        summary = node.get("synthesis") or {}
        description = synopsis(page) or synopsis(summary)
        index.append({
            "id": key, "parent_id": node["parent_id"], "kind": node.get("kind", "problem"),
            "name": node.get("title") or ("課題の捉え方" if mapping.language == "ja" else "Problem formulation"),
            "version": mapping.versions.get(key),
            "description": description or synopsis({"summary": node.get("problem") or node["hypothesis"]}),
            "open_question": page.get("open_question") or summary.get("open_question")
                             or row.get("open_question") or row.get("question"),
            "effort": dict(total) if key == root else row.get("effort", {}),
            "source_count": len(row.get("sources", [])), "replaced": bool(node.get("replaced")),
            "related": page.get("related", []), "needs_review": bool(tree.page_changes.get(key)),
        })
    result = {"index": index, "changed": list(tree.page_changes), "root_id": root}
    if selected not in pages:
        return result

    node = tree.node(selected)
    definition = mapping.definition(selected)
    page = mapping.pages.get(selected, {})
    scope = set(tree.subtree(selected))
    related = set(rows.get(selected, {}).get("related_attempts", []))
    attempts = [a for a in tree.attempts if a.get("hypothesis_id", a["id"]) in scope or a["id"] in related]
    synthesis = node.get("synthesis") or {}
    body = page.get("markdown") or synthesis.get("summary") or ""
    approach = definition.get("approach") or {}
    refs = mapping.refs.get(selected)
    if refs is None:
        refs = synthesis.get("references") or [{"kind": "observation", "id": key, "revision": None}
                                               for key in synthesis.get("evidence", definition.get("evidence", []))]
    result["page"] = {
        "id": selected, "version": mapping.versions.get(selected),
        "takeaway": page.get("takeaway"), "latest_addition": page.get("latest_addition"),
        "markdown": body, "principle": approach.get("principle") or definition.get("relevance")
                                      or definition.get("principle") or node["hypothesis"],
        "practices": approach.get("practices", []), "assumption": definition.get("assumption"),
        "conditions": page.get("conditions") or synthesis.get("conditions"),
        "sources": definition.get("sources", []), "confirmation": page.get("confirmation"),
        "citations": refs, "changes": tree.page_changes.get(selected, []),
        "backlinks": [row["id"] for row in index if selected in row["related"]],
        "hypotheses": [{"id": key, "title": tree.node(key).get("title") or tree.node(key)["hypothesis"],
                        "status": tree.local_status(key)} for key in tree.subtree(selected)
                       if key not in pages and not tree.node(key).get("kind") and key not in tree.by_attempt],
        "attempt_ids": [a["id"] for a in attempts],
        "in_flight": [a["id"] for a in attempts if a["status"] in ACTIVE_ATTEMPTS],
        "doubts": [{"id": a["id"], "text": text} for a in attempts
                   if (text := (a.get("review") or {}).get("doubt")
                       or (a.get("report_sections") or {}).get("limitations") or a.get("error"))],
        "version_count": len(mapping.page_versions[selected]),
    }
    if history:
        result["page"]["history"] = mapping.page_history[selected]
        result["page"]["legacy_summaries"] = [s for s in node.get("synthesis_history", []) if "page_version" not in s]
    return result
