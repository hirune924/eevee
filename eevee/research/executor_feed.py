"""Per-session Executor context and persistent receipts for live user directions."""

import asyncio

from . import directions
from .context import present


def initial_context(context):
    """Project the stored assignment. Full plans and evidence remain addressable by ID."""
    data = context.copy()
    if context.get("independent"):
        data = present(context, "prompt_version", "objective", "user_directions", "note_revisions",
                       "pending_history", "purpose", "independent", "deliverable", "starting_artifact",
                       "starting_attempt_id", "verification", "evaluation", "evaluation_contract_id", "baseline",
                       "screening_plan", "counterexamples", "assignment_note")
        if hypothesis := context.get("hypothesis"):
            data["hypothesis"] = present(hypothesis, "id", "hypothesis", "test", "implementation_check")
    if "strategy" in data and data.get("problem") == data["strategy"].get("problem"):
        data["strategy"] = {k: v for k, v in data["strategy"].items() if k != "problem"}
    if "evidence" in data:
        data["evidence"] = [prior_result(row) for row in data["evidence"]]
    return data


def prior_result(row):
    # Keep the intended approach whenever the actual implementation is unknown.
    plan = row.get("plan") or {}
    if not (row.get("review") and row.get("actual_method") and plan.get("intent")):
        return row
    return row | {"plan": present(plan, "revision") | {
        "intent": present(plan["intent"], "conditions", "assumptions", "inputs")}}


def evidence_view(attempt):
    """Read one trial without recursively embedding its assignment."""
    omit = {"context", "plan_history", "review_history", "observation_history", "request_signature"}
    if attempt.get("title"):
        omit.add("goal")
    return {k: v for k, v in attempt.items() if k not in omit}


def reference_scope(state):
    run = state["run"]
    for key in ("goal", "user_request", "notes"):
        run.pop(key, None)
    run["originals"] = "tree_read(view='directions', revision=N), 0 for objective"
    return state


class ExecutorFeed:
    def __init__(self, attempt, context):
        self.run_id = attempt["run_id"]
        self.attempt_id = attempt["id"]
        self.initial = attempt.get("started_user_revision", attempt.get("user_revision", 0))
        self.plans = {} if context.get("independent") else {
            p["attempt_id"]: p for p in context.get("in_flight", [])}
        self.lock = asyncio.Lock()
        self.outstanding = set()

    def applies(self, run, revision):
        target = directions.audience(run, revision)
        return (target == "all" or target == "future" and revision <= self.initial
                or isinstance(target, list) and self.attempt_id in target)

    def scope(self, run, state):
        """Keep history available while distinguishing instructions meant for someone else."""
        if not run.get("direction_audiences"):
            return
        for item in state.get("items", [state]):
            if item.get("revision"):
                item["addressed_to_you"] = self.applies(run, item["revision"])
        if "run" in state:
            state["run"]["addressed_revisions"] = [
                n for n in directions.current(run)["note_revisions"] if self.applies(run, n)]

    def board(self, data, *, detail=False, known_revisions=None):
        """Diff the board only after all matches have been computed from full records."""
        current = {p["attempt_id"]: p for p in data["in_flight"]}
        if not detail:
            previous = self.plans if known_revisions is None else known_revisions
            rows = []
            for key, row in current.items():
                same = self.plans.get(key) == row if known_revisions is None else previous.get(key) == row["revision"]
                if same:
                    row = present(row, "attempt_id", "revision", "first_publication", "status") | {"unchanged": True}
                rows.append(row)
            data = data | {"in_flight": rows, "departed": sorted(previous.keys() - current.keys())}
            # An active match points to the same intent already on the board.
            matches = []
            for match in data.get("matches", []):
                peer = current.get(match["attempt_id"])
                if peer and peer.get("intent") == match.get("intent"):
                    match = {k: v for k, v in match.items() if k != "intent"}
                    match["intent_ref"] = "in_flight"
                matches.append(match)
            if "matches" in data:
                data["matches"] = matches
        self.plans = current
        return data


def recipients(run, audience, feeds, store):
    if isinstance(audience, list):
        if not audience or not all(isinstance(i, str) for i in audience) or len(set(audience)) != len(audience):
            raise ValueError("Specify distinct Executor attempt IDs.")
        for key in audience:
            attempt = store.get("attempt", key)
            if (not attempt or attempt["run_id"] != run["id"] or attempt["status"] not in ("running", "queued")
                    or attempt.get("session_id") and key not in feeds
                    or (attempt.get("verification") or {}).get("kind") == "reproduction"):
                raise ValueError("Choose active Executor attempts from this study.")
    elif audience not in ("all", "future", "coordinator"):
        raise ValueError("Use all, future, coordinator or a list of Executor attempt IDs.")
    return [f for f in feeds.values() if f.run_id == run["id"] and
            (audience == "all" or isinstance(audience, list) and f.attempt_id in audience)]


def record(run, targets):
    if not targets:
        return None
    revision = len(run["notes"]) + 1
    return {"run_id": run["id"], "id": f"{run['id']}:{revision}", "revision": revision,
            "targets": {f.attempt_id: "pending" for f in targets}}


def status(store, run_id, *, detail=False):
    rows = store.list("executor_delivery", run_id)
    if rows and not detail:
        rows = [r for r in rows[:-1] if any(v != "confirmed" for v in r["targets"].values())] + rows[-1:]
    return [present(row, "revision", "targets") for row in rows]


def update(store, feed, revision, state):
    row = store.get("executor_delivery", f"{feed.run_id}:{revision}")
    before = row["targets"][feed.attempt_id]
    if before == "confirmed" or before == state:
        return
    store.save_delivery(row, feed.attempt_id, state)


async def deliver(store, feed, session, revision, text):
    # Native acceptance is not an acknowledgment by the model. A failed send also
    # leaves the original available at the next MCP request.
    async with feed.lock:
        try:
            message = (f"User direction [{revision}] for this assignment. Apply it now and confirm receipt "
                       f"with directions_ack(revisions=[{revision}]).\n{text}")
            await asyncio.wait_for(session.steer(message), 5)
        except asyncio.CancelledError:
            update(store, feed, revision, "unknown")
            raise
        except Exception:
            update(store, feed, revision, "undelivered")
        else:
            update(store, feed, revision, "sent")


def acknowledge(store, feed, revisions):
    if not isinstance(revisions, list) or not revisions or any(type(n) is not int for n in revisions):
        raise ValueError("Specify the received direction numbers.")
    for n in revisions:
        row = store.get("executor_delivery", f"{feed.run_id}:{n}")
        if not row or feed.attempt_id not in row["targets"]:
            raise ValueError("Confirm only directions addressed to this live Executor.")
    for n in revisions:
        update(store, feed, n, "confirmed")
        feed.outstanding.discard(n)
    return {"confirmed": revisions}


def attach_pending(store, feed, data):
    if not feed.outstanding:
        return data
    run = store.get("run", feed.run_id)
    review = run.get("direction_review", {})
    pending = []
    for n in sorted(feed.outstanding):
        row = store.get("executor_delivery", f"{feed.run_id}:{n}")
        if n <= review.get("through", 0) and n not in review["active"]:
            pending.append({"revision": n, "status": "retired"})
        elif row["targets"][feed.attempt_id] == "undelivered" and data.get("revision") != n:
            pending.append({"revision": n, "message": run["notes"][n - 1]})
            update(store, feed, n, "offered")
        else:
            pending.append({"revision": n})
    return data | {"directions_to_ack": pending}
