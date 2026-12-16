"""Project the user instruction log without rewriting the user's words."""

from .context import present


PAGE = 20


def review(run, previous, through, retire, reason, restore=()):
    """Acknowledge only the reviewed prefix. A concurrent steering message stays pending."""
    prior = run.get("direction_review", {})
    current = prior.get("through", 0)
    if type(previous) is not int or previous != current:
        raise ValueError("The direction review changed. Read tree_read(view='directions') again.")
    if type(through) is not int or not current < through <= len(run["notes"]):
        raise ValueError("Review a new range of existing user directions.")
    active = set(prior.get("active", [])) | set(range(current + 1, through + 1))
    for ids in (retire, restore):
        if (not isinstance(ids, (list, tuple)) or any(type(i) is not int or not 1 <= i <= through for i in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("Use unique source revision numbers through the last reviewed direction.")
    if not active.issuperset(retire) or active.intersection(restore):
        raise ValueError("Only retire current instructions or restore inactive ones.")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Explain which directions still apply and why others expired.")
    return {"through": through, "active": sorted(active.difference(retire).union(restore)), "reason": reason.strip()}


def history(run, offset):
    if type(offset) is not int or offset < 0:
        raise ValueError("Use a non-negative direction offset.")
    notes = run["notes"]
    end = offset + PAGE
    return {"review": run.get("direction_review"), "total": len(notes), "offset": offset,
            "items": [{"revision": i, "message": note} for i, note in enumerate(notes[offset:end], offset + 1)],
            "next_offset": end if end < len(notes) else None}


def current(run):
    """Use the active originals, plus recent unreviewed instructions. Expose any backlog explicitly."""
    notes = run.get("notes", [])
    reviewed = run.get("direction_review", {})
    through = reviewed.get("through", 0)
    start = max(through, len(notes) - PAGE)
    revisions = [*reviewed.get("active", []), *range(start + 1, len(notes) + 1)]
    result = {"notes": [notes[i - 1] for i in revisions], "note_revisions": revisions,
              "user_revision": len(notes), "reviewed_through": through}
    if start > through:
        result["pending_history"] = (
            f"Before acting, read missing user directions {through + 1}–{start} via "
            f"tree_read(view='directions', offset={through}) and follow next_offset.")
    return result


def assignment(run):
    data = current(run)
    return {"user_directions": data["notes"], **present(data, "pending_history")}


def for_prompt(run, feed):
    data = current(run)
    previous = feed.previous.get("directions") if feed else None
    if feed:
        feed.changed("directions", data)
    if not data["user_revision"]:
        return ""
    delta = previous and not previous.get("pending_history")
    known = set(previous["note_revisions"]) if delta else set()
    through = data["reviewed_through"]
    entries = [f"[{i}] {note}" for i, note in zip(data["note_revisions"], data["notes"]) if i not in known]
    retired = sorted(i for i in known.difference(data["note_revisions"]) if i <= through)
    if not entries and not retired and delta and through == data["user_revision"]:
        return ""
    label = ("Changes to user directions" if delta else
             "Current user directions (replace earlier steering, later instructions take precedence)")
    lines = [f"{label}. Reviewed through {through}, latest revision {data['user_revision']}.", *entries]
    if retired:
        lines.append(f"Previously shown directions no longer active: {retired}.")
    if data.get("pending_history"):
        lines.append(data["pending_history"])
    if through < data["user_revision"]:
        lines.append("Review new directions via directions_update. Retire only fully obsolete instructions. "
                     "Use tree_read(view='decision') for the current set.")
    return "\n".join(lines)
