"""Antigravity worker policy and normalized event decoding."""

import sys

from ..runtime import Unsupported
from .permissions import validate

AGY_EFFORTS = ("low", "medium", "high", "xhigh", "max")
AGY_PERMISSION_DENIED = "Antigravity requested tool approval that the headless worker cannot grant."


def require_policy(policy, configured):
    if policy == configured and (
        policy == "external-sandbox" or (sys.platform == "darwin" and policy == "workspace-write")
    ):
        validate(policy)
        return
    raise Unsupported(
        "Antigravity requires macOS with workspace-write policy or an isolated Linux worker "
        "with external-sandbox policy"
    )


def decode(source):
    kind = source.get("event")
    payload = source.get(kind) if isinstance(kind, str) else None
    if not isinstance(payload, dict):
        return None, None
    native_id = payload.get("conversation_id")
    if not isinstance(native_id, str) or not native_id:
        native_id = None
    if kind == "step_update":
        step = payload.get("step_type")
        if step == "user_input":
            return native_id, {"kind": "started"}
        text, index = payload.get("text_delta"), payload.get("step_index")
        if step == "agent_response" and isinstance(text, str) and text and type(index) is int:
            return native_id, {"kind": "text_delta", "block": index, "text": text}
        tool = payload.get("tool_name")
        if step == "tool" and payload.get("state") == "ACTIVE" and isinstance(tool, str):
            return native_id, {
                "kind": "update",
                "parts": [{"kind": "tool", "name": tool, "summary": tool, "description": tool}],
            }
        return native_id, None
    if kind == "result":
        if payload.get("status") == "SUCCESS":
            response = payload.get("response")
            if isinstance(response, str):
                return native_id, {"kind": "result", "text": response}
        detail = "Antigravity did not complete the turn."
        error = payload.get("error")
        if isinstance(error, str):
            message = error.strip().lower()
            if "invalid model selection" in message or message.startswith(
                "antigravity model is unavailable."
            ):
                detail = "Antigravity model is unavailable. Choose a model from agy models."
            elif error == AGY_PERMISSION_DENIED:
                detail = AGY_PERMISSION_DENIED
            elif message in {
                "authentication required",
                "authentication failed or timed out",
                "antigravity requires the worker to sign in.",
            }:
                detail = "Antigravity requires the worker to sign in."
        return native_id, {"kind": "result", "error": True, "text": detail}
    return None, None
