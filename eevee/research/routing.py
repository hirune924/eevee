"""Choose a native Executor once, when the assignment enters the study log."""

from ..agents.permissions import SECONDARY_CLAUDE_MODES

DEFAULT_SECONDARY_RATIO = 0.2
STRATEGY_REVIEW = "strategy_review"


def secondary_config(primary, config):
    if config is None:
        return None
    if (not isinstance(config, dict) or config.get("provider") not in ("codex", "claude")
            or config["provider"] == primary):
        raise ValueError("Choose a --secondary provider different from --provider.")
    ratio = config.get("ratio", DEFAULT_SECONDARY_RATIO)
    if type(ratio) not in (int, float) or not 0 <= ratio <= 1:
        raise ValueError("--secondary-ratio must be between 0 and 1.")
    model = config.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ValueError("Provide a nonempty --secondary-model or omit it.")
    secondary = {"provider": config["provider"], "ratio": ratio, "model": model}
    if (mode := config.get("permission_mode")) is not None:
        if config["provider"] != "claude" or mode not in SECONDARY_CLAUDE_MODES:
            raise ValueError("Choose a supported permission mode for secondary Claude Code.")
        secondary["permission_mode"] = mode
    return secondary


def provider_model(run, provider):
    config = run if provider == run["provider"] else run["secondary"]
    return config.get("model") or run.get("resolved_models", {}).get(provider)


def executor_assignment(run, tree, attempt, purpose):
    """Count committed dispatches (including queued ones), never retries of the same request."""
    if attempt.get("verification", {}).get("kind") == "reproduction":
        return {}  # The evaluator runs the frozen artifact without a native agent.
    primary = run["provider"]
    secondary = run.get("secondary")
    if not secondary:
        return {}
    other = secondary["provider"]
    purpose = (purpose or "").strip().casefold()
    if purpose == STRATEGY_REVIEW:
        return {"provider": other, "routing_reason": STRATEGY_REVIEW}
    ratio = secondary["ratio"]
    previous = [a for a in tree.attempts if a.get("provider")]
    if not ratio:
        return {"provider": primary, "routing_reason": "primary"}
    if ratio == 1:
        return {"provider": other, "routing_reason": "share"}
    parent = tree.by_attempt.get(attempt.get("parent"))
    if not parent and (node := attempt.get("hypothesis_id")):
        # An unsuccessful implementation may have no candidate to inherit.
        parent = next((a for a in reversed(tree.direct[node]) if a.get("provider")), None)
    direction = attempt.get("direction_id")
    new_direction = direction and not any(a.get("direction_id") == direction for a in previous)
    independent = purpose in {"explore", "challenge", "research"}
    # Allow up to half an assignment of lead for a fresh question and a little more
    # latitude for continuity. Long chains should not lock the whole study to one provider.
    deficit = (len(previous) + 1) * ratio - sum(a.get("provider") == other for a in previous)
    if parent and parent.get("provider") and parent.get("routing_reason") != STRATEGY_REVIEW:
        same_line = not independent and not new_direction
        if purpose in {"repair", "ablation"} or same_line and -0.5 <= deficit < 1.5:
            return {"provider": parent["provider"], "routing_reason": "continuation"}
    if deficit >= (0.5 if independent or new_direction else 1) - 1e-9:
        reason = "independent" if independent else "new_direction" if new_direction else "share"
        return {"provider": other, "routing_reason": reason}
    return {"provider": primary, "routing_reason": "primary"}
