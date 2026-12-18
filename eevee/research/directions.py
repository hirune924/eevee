"""Project the user instruction log without rewriting the user's words."""

from .context import present


PAGE = 20


def review(run, previous, through, retire, reason, restore=(), policy=None):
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
    result = {"through": through, "active": sorted(active.difference(retire).union(restore)), "reason": reason.strip()}
    if policy is not None:
        if not isinstance(policy, str) or not policy.strip():
            raise ValueError("Provide a current policy or omit it.")
        result["policy"] = policy.strip()
    return result


def audience(run, revision):
    return run.get("direction_audiences", {}).get(str(revision), "all")


def original(run, revision):
    item = {"revision": revision, "message": run["notes"][revision - 1]}
    target = audience(run, revision)
    if target != "all":
        item["audience"] = target
    return item


def history(run, offset, revision=None):
    if type(offset) is not int or offset < 0:
        raise ValueError("Use a non-negative direction offset.")
    notes = run["notes"]
    if revision is not None:
        if type(revision) is not int or not 0 <= revision <= len(notes):
            raise ValueError("Use 0 for the objective or an existing direction number.")
        if revision == 0:
            return {"revision": 0, **present(run, "user_request", "goal", "completion_condition", "max_attempts")}
        reviewed = run.get("direction_review", {})
        status = ("unreviewed" if revision > reviewed.get("through", 0) else
                  "active" if revision in reviewed["active"] else "retired")
        return original(run, revision) | {"status": status}
    end = offset + PAGE
    return {"review": run.get("direction_review"), "total": len(notes), "offset": offset,
            "items": [original(run, i) for i in range(offset + 1, min(end, len(notes)) + 1)],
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


def assignment(run, attempt_id=None):
    data = current(run)
    ids = []
    for i in data["note_revisions"]:
        target = audience(run, i)
        if target in ("all", "future") or isinstance(target, list) and attempt_id in target:
            ids.append(i)
    return {"user_directions": [run["notes"][i - 1] for i in ids], "note_revisions": ids,
            **present(data, "pending_history")}


def recovery_policy(run, known, store):
    """Summarize only acknowledged, still active instructions. Return the IDs actually covered."""
    review = run.get("direction_review", {})
    active = set(review.get("active", []))
    if not active:
        return [], set()
    if review.get("policy"):
        return [review["policy"]], active & known
    # Older studies recorded a rationale for each range. Never reintroduce a retired
    # instruction via a mixed rationale or substitute it for an unseen original.
    summaries, covered = [], set()
    start, prior = 1, set()
    for row in store.list("direction_review", run["id"]):
        end = row["through"]
        if end > review["through"]:
            break
        ids = set(range(start, end + 1))
        # A rationale explaining a retirement or restoration may quote obsolete policy.
        then = set(row["active"])
        if (ids and ids <= known and then == prior | ids and then <= active
                and len(row["reason"]) < sum(len(run["notes"][i - 1]) for i in ids)):
            label = str(end) if start == end else f"{start}–{end}"
            summaries.append(f"[{label}] {row['reason']}")
            covered.update(ids)
        start, prior = end + 1, then
    return summaries, covered


def for_prompt(run, feed, *, restoring=False, store=None):
    data = current(run)
    previous = feed.previous.get("directions") if feed else None
    if feed:
        feed.changed("directions", present(data, "note_revisions", "pending_history"))
    if not data["user_revision"]:
        return ""
    # A paged backlog advertised only a partial set. Re-establish the active set once the gap closes.
    reset = previous and previous.get("pending_history") and not data.get("pending_history")
    known = set(previous["note_revisions"]) if previous and not reset else set()
    if feed:
        known.update(feed.steered)
        feed.steered.clear()
    through = data["reviewed_through"]
    retired = sorted(i for i in known.difference(data["note_revisions"]) if i <= through)
    policy = []
    if restoring:
        policy, known = recovery_policy(run, known, store)
    entries = []
    for i, note in zip(data["note_revisions"], data["notes"]):
        if i not in known:
            target = audience(run, i)
            prefix = f"(audience: {target}) " if target != "all" else ""
            entries.append(f"[{i}] {prefix}{note}")
    delta = previous and not restoring and not reset
    if not entries and not retired and delta and through == data["user_revision"]:
        return ""
    label = ("Changes to user directions" if delta else
             "Current user directions (replace earlier steering, later instructions take precedence)")
    lines = [f"{label}. Reviewed through {through}, latest revision {data['user_revision']}."]
    if policy:
        lines.append(f"Coordinator summary of active directions {run['direction_review']['active']}. "
                     "Originals take precedence. "
                     "Check uncertain details with tree_read(view='directions', revision=N).")
        lines.extend(policy)
    lines.extend(entries)
    if retired:
        lines.append(f"Previously shown directions no longer active: {retired}.")
    if data.get("pending_history"):
        lines.append(data["pending_history"])
    if through < data["user_revision"]:
        lines.append(f"Review revisions {through + 1}–{data['user_revision']} via directions_update, "
                     "including live messages.")
    return "\n".join(lines)
