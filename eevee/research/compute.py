"""FIFO admission for compute-heavy Executor work and development evaluations."""

import asyncio
from contextlib import asynccontextmanager
from typing import Literal


Workload = Literal["compute", "light"]


def validate_slots(value):
    if value is not None and (type(value) is not int or value < 1):
        raise ValueError("Use a positive integer for compute_slots or omit it.")
    return value


class ComputePool:
    """One entry per owner. A repeated MCP call keeps its place in line."""

    def __init__(self, slots):
        self.slots = validate_slots(slots)
        self.requests = {}

    def state(self):
        return {"slots": self.slots,
                "holding": [key for key, ticket in self.requests.items() if ticket.done()],
                "waiting": [key for key, ticket in self.requests.items() if not ticket.done()]}

    def _admit(self):
        for index, ticket in enumerate(self.requests.values()):
            if index >= self.slots:
                break
            if not ticket.done():
                ticket.set_result(True)

    async def acquire(self, key, timeout=None):
        if self.slots is None:
            return True
        if key not in self.requests:
            self.requests[key] = asyncio.get_running_loop().create_future()
            self._admit()
        ticket = self.requests[key]
        if not ticket.done():
            # A tool timeout must not cancel a shared ticket or move it to the back.
            await asyncio.wait([ticket], timeout=timeout)
        return ticket.done() and ticket.result() and self.requests.get(key) is ticket

    def release(self, key):
        ticket = self.requests.pop(key, None)
        if ticket is not None:
            if not ticket.done():
                ticket.set_result(False)
            self._admit()

    @asynccontextmanager
    async def evaluation(self, key):
        try:
            await self.acquire(key)
            yield
        finally:
            self.release(key)
