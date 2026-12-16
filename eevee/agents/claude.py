"""Persistent Claude Code sessions using Anthropic's streaming Agent SDK."""

from __future__ import annotations

from contextlib import aclosing, asynccontextmanager
from uuid import uuid4

from .session import ContextWindow, Decision, Interaction, NativeResult, SessionEvents, SessionOptions


def tool_output(content):
    if isinstance(content, str):
        return content
    return "\n".join(item["text"] for item in content or []
                     if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str))


def claude_interaction(tool_name, inputs, context) -> Interaction:
    if tool_name == "AskUserQuestion":
        keys = tuple(question["question"] for question in inputs.get("questions", []))
        return Interaction("Claude Code", tool_name, inputs, answer_keys=keys)
    details = {
        "tool_input": inputs,
        "reason": context.title or context.decision_reason or context.description,
        "path": context.blocked_path,
    }
    return Interaction("Claude Code", tool_name, details, ("approve", "decline", "cancel"))


def claude_reply(tool_name, inputs, decision: Decision):
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    if tool_name == "AskUserQuestion" and decision.action == "answer":
        return PermissionResultAllow(updated_input={**inputs, "answers": decision.answer})
    if tool_name != "AskUserQuestion" and decision.action == "approve":
        return PermissionResultAllow(updated_input=inputs)
    return PermissionResultDeny(message="The request was declined or canceled.", interrupt=decision.action == "cancel")


@asynccontextmanager
async def open_claude(options: SessionOptions, events: SessionEvents):
    try:
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, HookMatcher
    except ModuleNotFoundError as error:
        if error.name != "claude_agent_sdk":
            raise
        raise RuntimeError("Install Claude support with `uv sync --extra claude`.") from error

    async def can_use_tool(tool_name, inputs, context):
        interaction = claude_interaction(tool_name, inputs, context)
        return claude_reply(tool_name, inputs, await events.request(interaction))

    async def on_tool(data, _tool_id, _context):
        events.progress(data.get("tool_name", "tool completed"))
        return {}

    async def on_user_message(data, _tool_id, _context):
        events.progress("user message received")
        return {}

    new_id = str(uuid4()) if options.persist and not options.resume_id else None
    system = options.system if options.read_only else {"type": "preset", "preset": "claude_code", "append": options.system}
    servers = {}
    if options.mcp_stdio:
        command, *arguments = options.mcp_stdio
        servers["eevee"] = {"type": "stdio", "command": command, "args": arguments}
    sdk_options = ClaudeAgentOptions(
        cli_path=options.cli, cwd=options.cwd, env=options.env, model=options.model, effort=options.effort,
        max_turns=options.max_turns, system_prompt=system,
        session_id=new_id, resume=options.resume_id,
        tools=[] if options.read_only else None,
        permission_mode="default" if options.read_only else options.permissions.get("mode"),
        setting_sources=[] if options.read_only else ["user", "project", "local"],
        strict_mcp_config=options.read_only,
        mcp_servers=servers,
        allowed_tools=[f"mcp__eevee__{name}" for name in options.allowed_tools],
        can_use_tool=can_use_tool,
        hooks={"PostToolUse": [HookMatcher(hooks=[on_tool])], "UserPromptSubmit": [HookMatcher(hooks=[on_user_message])]},
        extra_args={} if options.persist else {"no-session-persistence": None},
    )
    async with ClaudeSDKClient(options=sdk_options) as client:
        yield ClaudeSession(client, options.resume_id or new_id or "", options.model, events)


class ClaudeSession:
    def __init__(self, client, session_id, model, events: SessionEvents):
        self.client = client
        self.id = session_id
        self.model = model
        self.events = events
        self.pending_input: set[str] = set()
        self.running = False
        self.compacting = False

    async def _send(self, text: str) -> None:
        message_id = str(uuid4())

        async def message():
            yield {"type": "user", "uuid": message_id, "message": {"role": "user", "content": text}, "parent_tool_use_id": None}

        self.pending_input.add(message_id)
        try:
            await self.client.query(message())
        except BaseException:
            self.pending_input.discard(message_id)
            raise

    async def steer(self, message: str) -> None:
        if not self.running or self.compacting:
            raise RuntimeError("No active Claude Code turn.")
        await self._send(message)

    async def interrupt(self) -> None:
        if self.running:
            await self.client.interrupt()

    async def context_window(self):
        read = getattr(self.client, "get_context_usage", None)
        if read and not self.running:
            info = await read()
            return ContextWindow.read(info.get("totalTokens"), info.get("maxTokens"))
        return None

    async def compact(self) -> NativeResult:
        if self.running or self.compacting:
            raise RuntimeError("Claude Code is busy.")
        self.compacting = True
        try:
            return await self.run("/compact")
        finally:
            self.compacting = False

    async def run(self, prompt: str) -> NativeResult:
        from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolResultBlock, ToolUseBlock, UserMessage

        result = NativeResult(model=self.model, turns=0)
        tools = {}
        self.running = True
        try:
            await self._send(prompt)
            async with aclosing(self.client.receive_messages()) as messages:
                async for message in messages:
                    if getattr(message, "subtype", None) == "compact_boundary":
                        result.context_compacted = True
                    elif isinstance(message, AssistantMessage) and message.parent_tool_use_id is None:
                        result.model = message.model or result.model
                        if (self.events.model_resolved and not self.model and message.model
                                and not message.model.startswith("<")):
                            self.model = message.model
                            self.events.model_resolved(message.model)
                        for block in message.content:
                            if isinstance(block, ToolUseBlock):
                                self.events.progress(block.name)
                                if self.events.activity and block.name != "AskUserQuestion":
                                    command = block.input.get("command") if block.name == "Bash" else None
                                    tools[block.id] = (block.name, command)
                                    self.events.activity({"kind": "tool_start", "name": block.name, "command": command})
                        text = "\n".join(block.text for block in message.content if isinstance(block, TextBlock)).strip()
                        if text:
                            result.text = text
                            self.events.text(text)
                    elif (self.events.activity and isinstance(message, UserMessage)
                          and isinstance(message.content, list)):
                        for block in message.content:
                            if isinstance(block, ToolResultBlock) and block.tool_use_id in tools:
                                name, command = tools.pop(block.tool_use_id)
                                record = {"kind": "tool_result", "name": name, "command": command,
                                          "status": "failed" if block.is_error else "completed"}
                                if name == "Bash":
                                    record["text"] = tool_output(block.content)
                                self.events.activity(record)
                    elif isinstance(message, ResultMessage):
                        result.text = message.result or result.text
                        result.turns += message.num_turns
                        usage = message.usage or {}
                        result.usage.input_tokens += usage.get("input_tokens", 0)
                        result.usage.output_tokens += usage.get("output_tokens", 0)
                        result.usage.cache_read_tokens += usage.get("cache_read_input_tokens", 0)
                        result.usage.cache_creation_tokens += usage.get("cache_creation_input_tokens", 0)
                        if message.subtype == "error_max_turns" or message.terminal_reason == "max_turns":
                            result.stop_reason = "max_turns"
                            return result
                        if message.terminal_reason in {"aborted_streaming", "aborted_tools"}:
                            result.stop_reason = "interrupted"
                            return result
                        if message.is_error:
                            raise RuntimeError(message.result or "; ".join(message.errors or []) or message.subtype)
                        if message.user_message_uuids is not None:
                            self.pending_input.difference_update(message.user_message_uuids)
                        elif message.user_message_uuid is not None:
                            self.pending_input.discard(message.user_message_uuid)
                        else:
                            # Older CLI versions report a result without input IDs.
                            self.pending_input.clear()
                        # A standalone slash command may produce a result without an echoed input UUID.
                        if self.compacting or not self.pending_input:
                            return result
        finally:
            self.running = False
            self.pending_input.clear()
        raise RuntimeError("Claude Agent SDK returned no result")
