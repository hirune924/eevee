"""Versioned citations into the existing trial, review, plan and map records."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Citation(BaseModel):
    """id is an attempt ID, or the stable tree node ID for a page. Omit revision for the current version."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["observation", "plan", "review", "page"]
    id: str = Field(min_length=1)
    revision: int | str | None = None


def key(ref):
    return ref["kind"], ref["id"]


def current(tree, kind, target):
    if kind == "page":
        return tree.solution_map.versions.get(target)
    item = tree.by_attempt.get(target)
    if not item:
        return None
    if kind == "plan":
        return (item.get("plan") or {}).get("revision")
    if kind == "review":
        return item["review"].get("revision", 0) if item.get("review") else None
    if item["status"] not in {"queued", "running"}:
        return item.get("observation_revision", 0)
    return None


def bind(tree, citations, evidence=(), *, through=None, publishing=None):
    """Resolve shorthand only when writing. Reading must never invent a reference to a newer source."""
    refs = {}
    for target in evidence:
        for kind in ("observation", "review"):
            revision = current(tree, kind, target)
            if revision is not None:
                refs[kind, target] = {"kind": kind, "id": target, "revision": revision}
    for raw in citations:
        cite = Citation.model_validate(raw)
        kind, target = cite.kind, cite.id
        latest = current(tree, kind, target)
        if kind == "page" and publishing and target in publishing and cite.revision in (None, publishing[target]):
            latest = publishing[target]
        version = latest if cite.revision is None else cite.revision
        if version is None:
            raise ValueError(f"No {kind} available for {target} in this study.")
        if version != latest:
            if kind == "page":
                known = version in tree.solution_map.page_versions.get(target, ())
            elif kind == "plan":
                known = any(row["revision"] == version for row in tree.plans.get(target, ()))
            else:
                old = tree.store.get(kind + "_history", f"{target}:{version}")
                known = (old and old["run_id"] == tree.root_id and old["attempt_id"] == target
                         and old["revision"] == version)
            if not known:
                raise ValueError(f"Unknown {kind} revision for {target} in this study.")
        if kind == "observation" and through is not None and version > through:
            raise ValueError("The cited observation was not visible at this decision.")
        refs[kind, target] = {"kind": kind, "id": target, "revision": version}
    return list(refs.values())


def changes(tree, refs):
    updates = []
    for ref in refs:
        latest = current(tree, *key(ref))
        if latest != ref["revision"]:
            updates.append(ref | {"current": latest})
    return updates


def history(store, attempt):
    """Only materialize old reports when the user or an agent opens the evidence."""
    return {kind + "_history": [row["value"] for row in store.list(kind + "_history", attempt["run_id"])
                               if row["attempt_id"] == attempt["id"]]
            for kind in ("review", "observation")}
