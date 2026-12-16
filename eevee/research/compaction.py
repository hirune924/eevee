"""Choose a quiet turn boundary for native Coordinator compaction."""

import asyncio

from .tree import ACTIVE_ATTEMPTS, HypothesisTree


class Compaction:
    """One request per high-occupancy spell, independent of trial count or cumulative usage."""

    def __init__(self, store, run_id, notify):
        self.store = store
        self.run_id = run_id
        self.notify = notify
        self.armed = True

    def ready(self, notes):
        run = self.store.get("run", self.run_id)
        if (run["status"] != "running" or run.get("conclusion_proposal") or run["notes"] != notes
                or run.get("direction_review", {}).get("through", 0) != len(notes)):
            return False
        if any(a["status"] == "pending" for a in self.store.list("approval", self.run_id)):
            return False
        tree = HypothesisTree(self.store, run)
        return not tree.unreviewed() and any(a["status"] in ACTIVE_ATTEMPTS for a in tree.attempts)

    async def before_wait(self, session, notes):
        if not self.ready(notes):
            return False
        try:
            window = await asyncio.wait_for(session.context_window(), timeout=5)
        except Exception as error:
            self.notify(self.run_id, "context.measurement_failed", {"error": type(error).__name__})
            return False
        if window is None:
            return False
        if window.used < 0.75 * window.capacity:
            self.armed = True
            return False
        # The SDK query above can yield to an Executor, a pause, a new instruction or an approval.
        if not self.armed or not self.ready(notes):
            return False
        self.armed = False
        usage = {"used": window.used, "capacity": window.capacity}
        self.notify(self.run_id, "context.compaction_started", usage)
        try:
            result = await session.compact()
        except Exception as error:
            self.notify(self.run_id, "context.compaction_failed", usage | {"error": type(error).__name__})
            # A provider may have rewritten history before the error. Restore from the study next turn.
            return True
        event = "context.compacted" if result.context_compacted else "context.compaction_skipped"
        self.notify(self.run_id, event, usage)
        return result.context_compacted
