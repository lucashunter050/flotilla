"""Antigravity CLI stream-json input and output for one native turn."""

import os
import subprocess
import time

from ..runtime import Unsupported
from .permissions import validate
from .process_host import write_json_line

AGY_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def require_policy(policy, configured):
    if policy != "external-sandbox" or configured != "external-sandbox":
        raise Unsupported("Antigravity requires an isolated worker with external-sandbox policy")
    validate(policy)


def command(config, native_id, policy, model, effort):
    require_policy(policy, config.engine_permission_policy)
    args = [
        config.agy_binary,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--dangerously-skip-permissions",
    ]
    if native_id:
        args += ["--conversation", native_id]
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    return args


def lines(process, prompt):
    with process.stdin as stream:
        fd = stream.fileno()
        os.set_blocking(fd, False)
        write_json_line(
            fd, {"event": "user", "message": {"content": prompt}}, time.monotonic() + 20
        )
    yield from iter(lambda: process.stdout.readline(2_000_001), "")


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
            if "invalid model selection" in message:
                detail = "Antigravity model is unavailable. Choose a model from agy models."
            elif message in {"authentication required", "authentication failed or timed out"}:
                detail = "Antigravity requires the worker to sign in."
        return native_id, {"kind": "result", "error": True, "text": detail}
    return None, None


def finish(process, event):
    try:
        exit_code = process.wait(timeout=5)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Antigravity did not exit after returning its result") from exc
    if exit_code and not event.get("error"):
        raise RuntimeError("Antigravity exited unsuccessfully after returning its result")
