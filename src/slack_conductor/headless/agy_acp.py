"""Antigravity ACP stdio transport with native prompt steering."""

import json
import os
import queue
import threading
import time
from concurrent.futures import Future

from .agy_stream import AGY_PERMISSION_DENIED
from .agy_transcript import AgyTranscript
from .process_host import Rejected, write_json_line

MAX_EVENT = 2_000_000
STEER_POLL = 0.1
_POLL_STEERS = object()
_ACCEPT_EDITS = "accept-edits"


def _rpc_error(source):
    error = source.get("error")
    detail = str(error.get("message", "") if isinstance(error, dict) else "").lower()
    if "authenticat" in detail or "sign in" in detail:
        return "Antigravity requires the worker to sign in."
    if "model" in detail and any(word in detail for word in ("invalid", "unknown", "unavailable")):
        return "Antigravity model is unavailable. Choose a model from agy models."
    return "Antigravity rejected the ACP request."


class AgyACP:
    """Own one active Flotilla turn and its native ACP prompt requests."""

    def __init__(self, process):
        self.process = process
        self._fd = process.stdin.fileno()
        os.set_blocking(self._fd, False)
        self._lock = threading.Lock()
        self._events = queue.Queue()
        self._calls = {}
        self._prompts = {}
        self._steer_receipts = {}
        self._transcript = None
        self._initial_prompt = None
        self._next_id = 0
        self._latest = None
        self._session_id = None
        self._settings = {}
        self._workspace_write = False
        self._mode_confirmed = Future()
        self._permission_denied = False
        self._closed = False
        self._write_failed = False
        self._picked_up = False
        self._text = []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _send(self, **fields):
        write_json_line(self._fd, {"jsonrpc": "2.0", **fields}, time.monotonic() + 5)

    def _request(self, method, params, pending):
        if self._closed or self._write_failed:
            raise Rejected("Antigravity ACP input is unavailable")
        self._next_id += 1
        request_id = self._next_id
        response = Future()
        pending[request_id] = response
        try:
            self._send(id=request_id, method=method, params=params)
        except (OSError, ValueError):
            pending.pop(request_id)
            self._write_failed = True
            raise RuntimeError("Antigravity ACP input write could not be confirmed") from None
        return request_id, response

    def _call(self, method, **params):
        with self._lock:
            request_id, response = self._request(method, params, self._calls)
        try:
            return response.result(timeout=20)
        finally:
            with self._lock:
                self._calls.pop(request_id, None)

    def start(self, cwd, spec, native_id=None):
        self._workspace_write = spec.get("permission_policy") == "workspace-write"
        initialized = self._call(
            "initialize",
            protocolVersion=1,
            clientCapabilities={},
            clientInfo={"name": "flotilla", "version": "1"},
        )
        if initialized.get("protocolVersion") != 1:
            raise RuntimeError("Antigravity returned an unsupported ACP version")
        params = {"cwd": str(cwd), "mcpServers": []}
        if native_id:
            reply = self._call("session/resume", sessionId=native_id, **params)
        else:
            reply = self._call("session/new", **params)
        sid = reply.get("sessionId", native_id)
        if not isinstance(sid, str) or not sid or (native_id and native_id != sid):
            raise RuntimeError("Antigravity did not return the expected conversation identity")
        self._session_id = sid
        self._transcript = AgyTranscript(sid)
        modes = reply.get("modes")
        for key, name in (("model", "model"), ("effort", "thought_level")):
            if value := spec.get(key):
                reply = self._call(
                    "session/set_config_option", sessionId=sid, configId=name, value=value
                )
        current = {
            option.get("id"): option.get("currentValue")
            for option in reply.get("configOptions", [])
            if isinstance(option, dict)
        }
        self._settings = {"model": current.get("model"), "effort": current.get("thought_level")}
        if self._workspace_write:
            self._require_accept_edits(sid, modes)
        return sid

    def _require_accept_edits(self, sid, modes):
        if not isinstance(modes, dict) or not any(
            isinstance(mode, dict) and mode.get("id") == _ACCEPT_EDITS
            for mode in modes.get("availableModes") or []
        ):
            raise RuntimeError("Antigravity does not advertise accept-edits mode.")
        if modes.get("currentModeId") == _ACCEPT_EDITS:
            return
        self._call("session/set_mode", sessionId=sid, modeId=_ACCEPT_EDITS)
        try:
            self._mode_confirmed.result(timeout=20)
        except TimeoutError:
            raise RuntimeError("Antigravity did not confirm accept-edits mode.") from None

    def _emit(self, event, **fields):
        self._events.put(
            json.dumps(
                {
                    "event": event,
                    event: {"conversation_id": self._session_id, **fields},
                }
            )
        )

    def _prompt(self, prompt):
        self._latest, response = self._request(
            "session/prompt",
            {"sessionId": self._session_id, "prompt": [{"type": "text", "text": prompt}]},
            self._prompts,
        )
        return response

    def lines(self, prompt):
        with self._lock:
            self._initial_prompt = prompt
            self._emit("init", **self._settings)
            self._prompt(prompt)
        deadline = 0.0
        while True:
            timeout = None
            if self._transcript.watches:
                if time.monotonic() >= deadline:
                    with self._lock:
                        self._observe_steers()
                    deadline = time.monotonic() + STEER_POLL
                timeout = max(0, deadline - time.monotonic())
            try:
                event = self._events.get(timeout=timeout)
            except queue.Empty:
                continue
            if event is _POLL_STEERS:
                continue
            if event is None:
                return
            if isinstance(event, Exception):
                raise event
            yield event

    def steer_async(self, thread_id, native_turn_id, prompt, message_id):
        with self._lock:
            if self._latest is None or self._closed or self._session_id != thread_id:
                raise Rejected("Antigravity has no matching active turn")
            # A delayed copy of the foreground input must not acknowledge a
            # steering request with exactly the same text.
            position = self._transcript.position() if prompt != self._initial_prompt else None
            self._prompt(prompt)
            receipt = Future()
            self._steer_receipts[self._latest] = receipt
            was_watching = bool(self._transcript.watches)
            self._transcript.watch(self._latest, prompt, position)
            if not was_watching and self._transcript.watches:
                self._events.put(_POLL_STEERS)
            self._text.clear()
            return receipt

    def _observe_steers(self):
        if not self._steer_receipts:
            return
        for request_id in self._transcript.confirmations():
            receipt = self._steer_receipts.get(request_id)
            if receipt is not None and not receipt.done():
                receipt.set_result(None)
                self._emit("steer_ack")

    def _pickup(self):
        if not self._picked_up:
            self._picked_up = True
            self._emit("step_update", step_type="user_input")

    def _update(self, params):
        if params.get("sessionId") != self._session_id:
            return
        update = params.get("update", {})
        kind = update.get("sessionUpdate")
        if (
            self._workspace_write
            and kind == "current_mode_update"
            and update.get("currentModeId") == _ACCEPT_EDITS
            and not self._mode_confirmed.done()
        ):
            self._mode_confirmed.set_result(None)
        if self._latest is None:
            return
        if kind == "agent_message_chunk":
            content = update.get("content", {})
            text = content.get("text")
            if content.get("type") == "text" and isinstance(text, str) and text:
                self._pickup()
                self._text.append(text)
                self._emit("step_update", step_type="agent_response", step_index=0, text_delta=text)
        elif kind in {"tool_call", "agent_thought_chunk", "user_message_chunk"}:
            self._pickup()
            if kind == "tool_call":
                self._emit(
                    "step_update",
                    step_type="tool",
                    state="ACTIVE",
                    tool_name=update.get("kind") or "tool",
                )

    def _receive(self, request_id, source):
        result = source.get("result")
        error = _rpc_error(source) if source.get("error") is not None else None
        if request_id in self._calls:
            response = self._calls[request_id]
            if error or not isinstance(result, dict):
                response.set_exception(RuntimeError(error or "Invalid Antigravity ACP response"))
            else:
                response.set_result(result)
            return
        self._observe_steers()
        response = self._prompts.pop(request_id, None)
        if response is None:
            return
        stop = result.get("stopReason") if isinstance(result, dict) else None
        if self._permission_denied:
            error = AGY_PERMISSION_DENIED
        if error or stop != "end_turn":
            response.set_exception(RuntimeError(error or "Antigravity did not complete the turn."))
        else:
            response.set_result(result)
        receipt = self._steer_receipts.pop(request_id, None)
        if receipt is not None:
            self._transcript.forget(request_id)
        if receipt is not None and not receipt.done():
            if failure := response.exception():
                receipt.set_exception(failure)
            else:
                receipt.set_result(result)
        # A response acknowledges its own prompt. Only the newest response
        # can end the Flotilla turn, since earlier prompts may be superseded.
        if request_id != self._latest:
            self._emit("steer_ack")
            return
        self._latest = None
        if not self._picked_up and stop == "end_turn":
            self._pickup()
        self._emit("steer_ack")
        self._emit(
            "result",
            status="SUCCESS" if stop == "end_turn" and not error else "ERROR",
            response="".join(self._text),
            error=error,
        )
        self._events.put(None)

    def _deny_permission(self, request_id, params):
        outcome = {"outcome": "cancelled"}
        if (
            self._workspace_write
            and self._latest is not None
            and params.get("sessionId") == self._session_id
        ):
            self._permission_denied = True
            for option in params.get("options") or []:
                if isinstance(option, dict) and option.get("kind") == "reject_once":
                    option_id = option.get("optionId")
                    if isinstance(option_id, str) and option_id:
                        outcome = {"outcome": "selected", "optionId": option_id}
                        break
        self._send(id=request_id, result={"outcome": outcome})

    def _read(self):
        failure = RuntimeError("Antigravity ACP disconnected")
        try:
            for line in iter(lambda: self.process.stdout.readline(MAX_EVENT + 1), ""):
                if len(line) > MAX_EVENT:
                    raise RuntimeError("Headless event exceeded size limit")
                source = json.loads(line)
                with self._lock:
                    request_id = source.get("id")
                    method = source.get("method")
                    if method == "session/update":
                        self._update(source.get("params", {}))
                    elif method and request_id is not None:
                        if method == "session/request_permission":
                            self._deny_permission(request_id, source.get("params") or {})
                        else:
                            self._send(
                                id=request_id, error={"code": -32601, "message": "Unsupported"}
                            )
                    elif request_id is not None:
                        self._receive(request_id, source)
        except (AttributeError, OSError, RuntimeError, ValueError) as exc:
            failure = (
                exc
                if isinstance(exc, RuntimeError)
                else RuntimeError("Antigravity ACP stream failed")
            )
        finally:
            with self._lock:
                self._closed = True
                if not self._mode_confirmed.done():
                    self._mode_confirmed.set_exception(failure)
                self._observe_steers()
                if self._transcript is not None:
                    self._transcript.close()
                for response in (
                    *self._calls.values(),
                    *self._prompts.values(),
                    *self._steer_receipts.values(),
                ):
                    if not response.done():
                        response.set_exception(failure)
                self._events.put(failure)
                self._events.put(None)

    def close(self):
        self.process.stdin.close()
        self._reader.join(timeout=2)
