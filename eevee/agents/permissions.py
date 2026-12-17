"""Read provider settings and the user's request from the native Interface session."""

import json
from hashlib import sha256
from pathlib import Path


CLAUDE_MODES = {"default", "acceptEdits", "auto", "dontAsk", "bypassPermissions", "plan"}
SECONDARY_CLAUDE_MODES = ("auto", "default", "acceptEdits")
CODEX_SANDBOXES = {"read-only", "workspace-write", "danger-full-access"}
CODEX_REVIEWERS = {"user", "auto_review", "guardian_subagent"}


def session_permissions(primary, provider, permissions, *, secondary_mode=None):
    """Keep native approval scopes separate. Do not translate bypass modes or writable roots."""
    if primary == provider:
        return ({"sandbox": "workspace-write"} if provider == "codex" else {}) | permissions
    if provider == "claude":
        if permissions.get("sandbox") == "read-only":
            return {"mode": "plan"}
        if secondary_mode is not None:
            if secondary_mode not in SECONDARY_CLAUDE_MODES:
                raise ValueError("Invalid secondary Claude permission mode.")
            return {"mode": secondary_mode}
        # Let Claude's own classifier review operations. Never turn a Codex grant
        # into an allow rule in a different provider or workspace.
        auto = permissions.get("reviewer") in ("auto_review", "guardian_subagent")
        return {"mode": "auto" if auto else "default"}
    return {"sandbox": "read-only" if permissions.get("mode") == "plan" else "workspace-write",
            "approval": "on-request", "reviewer": "auto_review"}


def interface_permissions(provider, binding, project):
    if provider == "claude":
        mode = binding.get("permission_mode")
        return {"mode": mode} if mode in CLAUDE_MODES else {}
    fallback = {"sandbox": "read-only"} if "permission_mode" in binding else {}
    if binding.get("web_search") in ("live", "indexed", "cached", "disabled"):
        fallback["web_search"] = binding["web_search"]
    for record in codex_rollout(binding):
        if record.get("type") != "turn_context":
            continue
        turn = record["payload"]
        if Path(turn.get("cwd", "")).resolve() != project:
            return fallback
        policy = turn.get("sandbox_policy") or {}
        sandbox = policy.get("type")
        profile = (turn.get("active_permission_profile") or {}).get("id")
        permissions = {}
        if profile and not profile.startswith(":"):
            permissions["profile"] = profile
        elif sandbox in CODEX_SANDBOXES:
            permissions["sandbox"] = sandbox
            if sandbox == "workspace-write":
                permissions["network"] = policy.get("network_access", False)
                permissions["roots"] = policy.get("writable_roots", [])
        elif sandbox == "external-sandbox":
            # An external sandbox applies to the Interface process, not the daemon.
            permissions["sandbox"] = "read-only"
        approval = turn.get("approval_policy")
        if approval in ("never", "on-request", "untrusted") or isinstance(approval, dict) and "granular" in approval:
            permissions["approval"] = approval
        if turn.get("approvals_reviewer") in CODEX_REVIEWERS:
            permissions["reviewer"] = turn["approvals_reviewer"]
        return fallback | permissions
    return fallback


def native_request(provider, binding):
    if provider == "claude":
        return binding.get("prompt")
    for record in codex_rollout(binding):
        item = record.get("payload") or {}
        if record.get("type") != "response_item" or item.get("type") != "message" or item.get("role") != "user":
            continue
        messages = [part["text"] for part in item.get("content", [])
                    if part.get("type") == "input_text" and part.get("text")
                    and not part["text"].startswith(("# AGENTS.md instructions ", "<environment_context>"))]
        if messages:
            return "\n".join(messages)
    return None


def codex_rollout(binding):
    # A single tool result can be larger than a block. Search complete records newest first.
    transcript = binding.get("transcript_path")
    if not transcript:
        return
    try:
        with Path(transcript).open("rb") as stream:
            end = stream.seek(0, 2)
            suffix = b""
            while end:
                start = max(0, end - 1024 * 1024)
                stream.seek(start)
                lines = (stream.read(end - start) + suffix).split(b"\n")
                end = start
                suffix = lines.pop(0) if start else b""
                for line in reversed(lines):
                    if b'"turn_context"' not in line and b'"response_item"' not in line:
                        continue
                    try:
                        record = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(record, dict):
                        yield record
    except OSError:
        return


def approval_signature(interaction, workspace, policy):
    """Compare the native request, without the model's display-only explanation."""
    if "approve" not in interaction.approvals or interaction.answer_keys:
        return None
    operation = interaction.name
    details = interaction.details
    codex_command = operation == "item/commandExecution/requestApproval" and details.get("command")
    claude_command = (interaction.client == "Claude Code" and operation == "Bash"
                      and details.get("tool_input", {}).get("command"))
    if operation == "item/permissions/requestApproval" and details.get("permissions"):
        scope = None  # The native permission object identifies the resource directly.
    elif workspace and (codex_command or claude_command):
        scope = str(workspace)
    else:
        return None
    # Codex sends a fresh timestamp even on identical command retries. Keep the command,
    # workspace, additional permissions and all other security-relevant fields in scope.
    ignored = {"reason"}
    if codex_command and interaction.client == "Codex":
        ignored.add("startedAtMs")
    request = {key: value for key, value in details.items() if key not in ignored}
    body = json.dumps([interaction.client, operation, scope, request, policy], sort_keys=True)
    return sha256(body.encode()).hexdigest()
