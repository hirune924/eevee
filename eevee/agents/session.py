"""Session and interaction contract shared by the native agent clients."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0


@dataclass(frozen=True)
class ContextWindow:
    """Occupancy of one live conversation, independent of cumulative billing counters."""

    used: int
    capacity: int

    @classmethod
    def read(cls, used, capacity):
        if type(used) is int and used >= 0 and type(capacity) is int and capacity > 0:
            return cls(used, capacity)
        return None


@dataclass(frozen=True)
class Interaction:
    client: str
    name: str
    details: dict[str, Any]
    approvals: tuple[str, ...] = ()
    answer_keys: tuple[str, ...] = ()

    def normalize_answer(self, answer: Any) -> Any:
        if not self.answer_keys:
            return answer
        if isinstance(answer, (str, list)) and len(self.answer_keys) == 1:
            answer = {self.answer_keys[0]: answer}
        if not isinstance(answer, dict) or set(answer) != set(self.answer_keys):
            raise ValueError("Provide answers keyed by the answer_keys in the request.")
        for value in answer.values():
            values = [value] if isinstance(value, str) else value
            if not isinstance(values, list) or not values or any(not isinstance(item, str) or not item.strip() for item in values):
                raise ValueError("Each answer must be a nonempty string or a list of nonempty strings.")
        return answer


@dataclass(frozen=True)
class Decision:
    action: str
    answer: Any = None


@dataclass(frozen=True)
class SessionOptions:
    cli: str
    cwd: str
    env: dict[str, str]
    system: str
    model: str | None
    effort: str | None
    read_only: bool
    max_turns: int | None
    allowed_tools: tuple[str, ...] = ()
    tool_timeout: int | float = 0
    resume_id: str | None = None
    persist: bool = False
    mcp_stdio: tuple[str, ...] = ()
    permissions: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SessionEvents:
    request: Callable[[Interaction], Awaitable[Decision]]
    text: Callable[[str], None]
    progress: Callable[[str], None]
    activity: Callable[[dict[str, Any]], None] | None = None
    # Providers can report a running thread total before a turn finishes.
    usage_total: Callable[[Usage], None] | None = None
    # Some native defaults are only known on the first assistant message.
    model_resolved: Callable[[str], None] | None = None


@dataclass
class NativeResult:
    text: str = ""
    usage: Usage = field(default_factory=Usage)
    model: str | None = None
    turns: int = 1
    stop_reason: str = "finished"
    context_compacted: bool = False


class NativeSession(Protocol):
    id: str

    async def run(self, prompt: str) -> NativeResult: ...

    async def context_window(self) -> ContextWindow | None: ...

    async def compact(self) -> NativeResult: ...

    async def steer(self, message: str) -> None: ...

    async def interrupt(self) -> None: ...
