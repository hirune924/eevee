"""Native session adapter for the official Codex App Server."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager

from .codex_rpc import CodexRPC
from .session import ContextWindow, Decision, Interaction, NativeResult, SessionEvents, SessionOptions, Usage


APPROVALS = {
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
    "item/commandExecution/requestHumanApproval",
}
USER_INPUT = "item/tool/requestUserInput"
MCP_INPUT = "mcpServer/elicitation/request"
WIRE_APPROVALS = {"approve": "accept", "decline": "decline", "cancel": "cancel"}


def codex_interaction(method, params) -> Interaction:
    if method not in APPROVALS | {USER_INPUT, MCP_INPUT}:
        raise ValueError(f"No Eevee handler for Codex request {method}")
    approval = method in APPROVALS or (
        method == MCP_INPUT and (params.get("mode") == "url" or (params.get("_meta") or {}).get("codex_approval_kind"))
    )
    supported = params.get("availableDecisions") or WIRE_APPROVALS.values()
    choices = tuple(action for action, wire in WIRE_APPROVALS.items() if wire in supported) if approval else ()
    questions = tuple(question["id"] for question in params.get("questions", [])) if method == USER_INPUT else ()
    details = {key: value for key, value in params.items() if key not in {"threadId", "turnId", "itemId", "environmentId"}}
    return Interaction("Codex", method, details, choices, questions)


def codex_reply(interaction: Interaction, reply: Decision):
    method, params = interaction.name, interaction.details
    action = reply.action
    if interaction.approvals and action not in interaction.approvals:
        action = "cancel"
    if method == USER_INPUT:
        answers = reply.answer if action == "answer" else {}
        return {"answers": {key: {"answers": [value] if isinstance(value, str) else value} for key, value in answers.items()}}
    if method == MCP_INPUT:
        if action in ("approve", "answer"):
            return {"action": "accept", "content": None if params.get("mode") == "url" else reply.answer or {}}
        return {"action": action, "content": None}
    if method == "item/permissions/requestApproval":
        return {"permissions": params.get("permissions", {}) if action == "approve" else {}, "scope": "turn"}
    return {"decision": WIRE_APPROVALS[action]}


@asynccontextmanager
async def open_codex(options: SessionOptions, events: SessionEvents):
    config = ['forced_login_method="chatgpt"']
    params = {"cwd": options.cwd, "modelProvider": "openai", "developerInstructions": options.system}
    if options.model:
        params["model"] = options.model
    if mode := options.permissions.get("web_search"):
        config.append(f"web_search={json.dumps(mode)}")
    if options.read_only:
        params["sandbox"] = "read-only"
    elif options.permissions:
        permissions = options.permissions
        roots = [options.cwd, *permissions.get("roots", ())]
        if profile := permissions.get("profile"):
            params.update(permissions=profile, runtimeWorkspaceRoots=roots)
        elif permissions.get("sandbox", "workspace-write") == "workspace-write":
            # Keep each attempt writable even outside a trusted Git repository.
            network = json.dumps(permissions.get("network", False))
            config.extend([
                'default_permissions="eevee-experiment"',
                'permissions.eevee-experiment={extends=":workspace",'
                'filesystem={":tmpdir"="read",":slash_tmp"="read"},network={enabled=' + network + '}}',
            ])
            params.update(permissions="eevee-experiment", runtimeWorkspaceRoots=roots)
        else:
            params["sandbox"] = permissions["sandbox"]
        if permissions.get("approval") is not None:
            params["approvalPolicy"] = permissions["approval"]
        if permissions.get("reviewer") is not None:
            params["approvalsReviewer"] = permissions["reviewer"]
    if options.effort:
        config.append(f"model_reasoning_effort={json.dumps(options.effort)}")
    if options.mcp_stdio:
        command, *arguments = options.mcp_stdio
        config.extend([
            f"mcp_servers.eevee.command={json.dumps(command)}",
            f"mcp_servers.eevee.args={json.dumps(arguments)}",
            f"mcp_servers.eevee.tool_timeout_sec={options.tool_timeout}",
            *(f'mcp_servers.eevee.tools.{name}.approval_mode="approve"' for name in options.allowed_tools),
        ])

    async def request(method, params):
        interaction = codex_interaction(method, params)
        return codex_reply(interaction, await events.request(interaction))

    async with CodexRPC.connect(options.cli, config, options.cwd, options.env, request) as rpc:
        account = (await rpc.call("account/read", {"refreshToken": False})).get("account")
        if not account or account.get("type") != "chatgpt":
            raise RuntimeError("ChatGPT subscription login required. Run `codex login`.")
        if options.resume_id:
            opened = await rpc.call("thread/resume", {**params, "threadId": options.resume_id, "excludeTurns": True})
        else:
            opened = await rpc.call("thread/start", {**params, "ephemeral": not options.persist})
        if params.get("permissions") == "eevee-experiment" and opened.get("sandbox", {}).get("type") == "readOnly":
            raise RuntimeError("Codex did not grant workspace write access to the Eevee work copy.")
        yield CodexSession(rpc, opened["thread"]["id"], opened.get("model") or options.model, events)


class CodexSession:
    def __init__(self, rpc, thread_id, model, events: SessionEvents):
        self.rpc = rpc
        self.id = thread_id
        self.model = model
        self.events = events
        self.turn_id = None
        self.usage_total = Usage()
        self.window = None
        self.compacting = False

    @staticmethod
    def _input(text):
        return [{"type": "text", "text": text, "text_elements": []}]

    async def steer(self, message: str) -> None:
        if not self.turn_id or self.compacting:
            raise RuntimeError("No active Codex turn.")
        await self.rpc.call("turn/steer", {
            "threadId": self.id, "expectedTurnId": self.turn_id, "input": self._input(message),
        })

    async def interrupt(self) -> None:
        if self.turn_id:
            await self.rpc.call("turn/interrupt", {"threadId": self.id, "turnId": self.turn_id})

    def tool_activity(self, method, item):
        name = item.get("type")
        if name not in {"commandExecution", "fileChange", "mcpToolCall", "webSearch", "dynamicToolCall"}:
            return
        if method == "item/started":
            self.events.activity({"kind": "tool_start", "name": name, "command": item.get("command")})
        elif method == "item/completed":
            record = {"kind": "tool_result", "name": name, "status": item.get("status")}
            if name == "commandExecution":
                record.update(command=item.get("command"), text=item.get("aggregatedOutput"), exit_code=item.get("exitCode"))
            self.events.activity(record)

    async def context_window(self):
        return self.window

    async def compact(self) -> NativeResult:
        if self.turn_id or self.compacting:
            raise RuntimeError("Codex is busy.")
        self.compacting = True
        try:
            # This RPC only acknowledges the request. The new turn ID arrives in the event stream.
            await self.rpc.call("thread/compact/start", {"threadId": self.id})
            return await self._complete_turn()
        finally:
            self.compacting = False

    async def run(self, prompt: str) -> NativeResult:
        started = await self.rpc.call("turn/start", {"threadId": self.id, "input": self._input(prompt)})
        self.turn_id = started["turn"]["id"]
        return await self._complete_turn()

    async def _complete_turn(self):
        self.window = None
        result = NativeResult(model=self.model)
        prior_usage = self.usage_total
        try:
            while True:
                method, payload = await self.rpc.notifications.get()
                if method == "eevee/disconnected":
                    raise RuntimeError(payload["message"])
                if payload.get("threadId") != self.id:
                    continue
                item = payload.get("item") or {}
                if self.compacting and not self.turn_id:
                    if method == "turn/started":
                        self.turn_id = payload["turn"]["id"]
                    elif item.get("type") == "contextCompaction" or method == "thread/compacted":
                        self.turn_id = payload.get("turnId")
                    if not self.turn_id:
                        continue
                if payload.get("turnId", self.turn_id) != self.turn_id:
                    continue
                if method in ("item/started", "item/completed", "item/commandExecution/outputDelta", "turn/plan/updated"):
                    self.events.progress(item.get("type", method))
                if self.events.activity and method in ("item/started", "item/completed"):
                    self.tool_activity(method, item)
                if method == "item/completed" and item.get("type") == "agentMessage":
                    result.text = item["text"]
                    self.events.text(result.text)
                elif method == "thread/tokenUsage/updated":
                    tokens = payload["tokenUsage"]
                    self.window = ContextWindow.read((tokens.get("last") or {}).get("totalTokens"),
                                                     tokens.get("modelContextWindow"))
                    usage = tokens["total"]
                    cached = usage.get("cachedInputTokens", 0)
                    self.usage_total = Usage(max(0, usage["inputTokens"] - cached), usage["outputTokens"], cached)
                    if self.events.usage_total:
                        self.events.usage_total(self.usage_total)
                elif method == "thread/compacted" or (
                        method == "item/completed" and item.get("type") == "contextCompaction"):
                    result.context_compacted = True
                elif method == "model/rerouted":
                    result.model = payload.get("toModel", result.model)
                elif method == "turn/completed" and payload["turn"]["id"] == self.turn_id:
                    status = payload["turn"]["status"]
                    if status == "interrupted":
                        result.stop_reason = status
                    elif status != "completed":
                        raise RuntimeError((payload["turn"].get("error") or {}).get("message", status))
                    result.usage = Usage(
                        max(0, self.usage_total.input_tokens - prior_usage.input_tokens),
                        max(0, self.usage_total.output_tokens - prior_usage.output_tokens),
                        max(0, self.usage_total.cache_read_tokens - prior_usage.cache_read_tokens),
                    )
                    return result
        finally:
            self.turn_id = None
