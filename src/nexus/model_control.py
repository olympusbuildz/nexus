"""Opt-in control of client text-model ids; no image or role settings are changed."""

from __future__ import annotations

import json
from typing import Any

from nexus.config import default_model, state_path
from nexus.roles import _has_image, classify, role_config


def control_path():
    return state_path(
        "MODEL_CONTROL_FILE", ".nexus_model_control.json", ".os3_bridge_model_control.json"
    )


def enabled() -> bool:
    try:
        data = json.loads(control_path().read_text())
        return isinstance(data, dict) and data.get("enabled") is True
    except (OSError, ValueError):
        return False


def save(value: bool) -> None:
    from nexus.setup_flow import write_private_line

    write_private_line(control_path(), json.dumps({"enabled": value}, separators=(",", ":")))


def apply(payload: dict[str, Any]) -> bool:
    """Apply the saved default to text chat only, respecting explicit role overrides.

    This endpoint is shared with other OpenAI clients: enabling this policy affects
    their text chat too, not just Rabbit. Image-bearing requests are never rewritten.
    """
    if not enabled() or _has_image(payload.get("messages")):
        return False
    if payload.get("model") == "grok-imagine-subscription":
        return False
    # OS3 Cipher attaches tools. Grok Build cannot execute them; locking the
    # request on grok-build also disables failover to chatgpt/xai. Leave tool
    # turns on the fallback chain (CONNECT.md / olympusbuildz/nexus).
    if payload.get("tools") or payload.get("functions"):
        return False
    role = classify(payload)
    if role_config().roles[role].model is not None or role in {"worker", "vision"}:
        return False
    # Structured housekeeping tools must retain their own routing.
    if role == "background" and payload.get("tools"):
        return False
    payload["model"] = default_model()
    return True
