"""Account for research sessions independently of observation and strategy revisions."""

from dataclasses import asdict

from ..agents.session import Usage


class MeteredSession:
    """Upsert one native thread, including when the same Coordinator resumes."""

    def __init__(self, store, run_id, role, attempt_id, provider):
        self.store = store
        self.record = dict(run_id=run_id, role=role, attempt_id=attempt_id, provider=provider)
        self.has_total = False

    def bind(self, session):
        self.session = session
        self.id = session.id
        key = f"{self.record['run_id']}:{self.record['attempt_id'] or 'coordinator'}:{session.id}"
        self.record["id"] = key
        self.counts = (self.store.get("agent_usage", key) or {}).get("counts", asdict(Usage()))

    def total(self, usage):
        # Codex reports cumulative values, including earlier turns of a resumed thread.
        self.has_total = True
        counts = asdict(usage)
        if counts != self.counts:
            self.store.put("agent_usage", self.record | {"counts": counts})
            self.counts = counts

    async def run(self, prompt):
        self.has_total = False
        return self._record(await self.session.run(prompt))

    async def context_window(self):
        if read := getattr(self.session, "context_window", None):
            return await read()
        return None

    async def compact(self):
        self.has_total = False
        return self._record(await self.session.compact())

    def _record(self, result):
        # Claude Code reports incremental input, cache reads, cache writes and output.
        if not self.has_total and getattr(result, "usage", None):
            self.total(Usage(**{k: self.counts[k] + v for k, v in asdict(result.usage).items()}))
        return result

    async def steer(self, message):
        return await self.session.steer(message)

    async def interrupt(self):
        return await self.session.interrupt()


def study_usage(store, run_id):
    """Keep missing telemetry distinct from zero usage. No session IDs in the viewer."""
    records = store.list("agent_usage", run_id)
    if not records:
        return None
    groups = {"total": {}, "coordinator": {}, "executor": {}, "attempts": {}}
    for item in records:
        destinations = [groups["total"], groups[item["role"]]]
        if provider := item.get("provider"):
            destinations.append(groups.setdefault("providers", {}).setdefault(provider, {}))
        if item["attempt_id"]:
            destinations.append(groups["attempts"].setdefault(item["attempt_id"], {}))
        for target in destinations:
            for name, value in item["counts"].items():
                target[name] = target.get(name, 0) + value
    return groups
