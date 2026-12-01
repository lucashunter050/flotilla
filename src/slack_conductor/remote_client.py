"""Outbound Mac connection; native credentials and execution never leave this host."""

import json
import logging
import os
import sqlite3
import threading
import time

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from .conductor.journal import Unconfirmed
from .headless.disk import DISK_WAIT_REASON, DiskPressure, is_disk_full
from .remote import MAX_MESSAGE, VERSION
from .remote_journal import Receipts
from .runtime import MUTATIONS, RUNTIME_VERSION, Unsupported, dispatch

log = logging.getLogger(__name__)


def write_status(state_dir, **values):
    path = state_dir / "remote-status.json"
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps({"at": time.time(), **values}))
        temporary.chmod(0o600)
        os.replace(temporary, path)
    except OSError as exc:
        if not is_disk_full(exc):
            raise


class Dispatcher:
    def __init__(self, config, conductor, runtime=None):
        if runtime is None:
            from .conductor.session_runtime import ConductorRuntime

            runtime = ConductorRuntime(config, conductor)
        self.runtime = runtime
        self.receipts = Receipts(config.state_dir / "remote.sqlite")

    def execute(self, message):
        method, args, key = message["method"], message["args"], message.get("key")
        durable = method.removeprefix("runtime.") in MUTATIONS
        if durable and not isinstance(key, str):
            return {"error": "Mutations require a durable command identity"}
        try:
            if durable:
                saved = self.receipts.begin(key, method, args)
                if saved is not None:
                    return saved
            response = self._response(method, args)
            if durable:
                self.receipts.finish(key, response)
            return response
        except DiskPressure:
            return {"retry": True, "retry_reason": DISK_WAIT_REASON}
        except Unconfirmed:
            return {"retry": True}
        except (OSError, sqlite3.OperationalError) as exc:
            if is_disk_full(exc):
                return {"retry": True, "retry_reason": DISK_WAIT_REASON}
            if isinstance(exc, OSError) and method.startswith("files."):
                return {"error": "File snapshot is unavailable on the Mac"}
            return {"retry": True}

    def _response(self, method, args):
        try:
            if method.startswith("files."):
                value = self.runtime.files(method, args)
            elif method.startswith("runtime."):
                if not self.runtime.ready():
                    raise Unconfirmed("Session runtime is reconnecting")
                value = dispatch(self.runtime, method.removeprefix("runtime."), args)
                if method in {"runtime.create", "runtime.recover"}:
                    self.receipts.bind({value["session_id"]: value["workspace_id"]})
                    self.runtime.bind({value["session_id"]: value["workspace_id"]})

            else:
                raise ValueError("Unknown remote operation")
            response = {"value": value}
        except Unconfirmed:
            raise
        except Unsupported as exc:
            response = {"error": str(exc)}
            if method == "runtime.submit":
                response["error_type"] = "submission_rejected"
        except (RuntimeError, ValueError, KeyError, TypeError) as exc:
            response = {"error": str(exc)}
        return response


def run_client(config, token, stop, *, conductor=None, runtime=None):
    if conductor is None and runtime is None:
        from .runtime_adapter import local_runtime

        runtime = local_runtime(config, daemon=True)
    dispatcher = Dispatcher(config, conductor, runtime)
    runtime = dispatcher.runtime
    runtime.start(dispatcher.receipts.bindings())
    control = None
    if config.runtime_adapter == "headless" or config.conductor_control == "accessibility":
        from .runtime_local import RuntimeServer

        control = RuntimeServer(config.state_dir, runtime)
        control.start()
    delay = 1
    try:
        while not stop.is_set():
            peer = None
            heartbeat_stop = threading.Event()
            heartbeat = None
            try:
                with connect(
                    config.server_url,
                    additional_headers={
                        "Authorization": "Bearer " + token,
                        "X-Client-ID": config.client_id,
                    },
                    max_size=MAX_MESSAGE,
                    open_timeout=10,
                    close_timeout=2,
                    ping_interval=15,
                    ping_timeout=20,
                ) as peer:
                    hello = json.loads(peer.recv(timeout=10))
                    if (
                        hello.get("version") != VERSION
                        or hello.get("runtime_version") != RUNTIME_VERSION
                    ):
                        raise ValueError("Server protocol is incompatible")
                    runtime.bind(hello["bindings"])
                    try:
                        dispatcher.receipts.bind(hello["bindings"])
                    except (OSError, sqlite3.OperationalError) as exc:
                        if config.runtime_adapter != "headless" or not is_disk_full(exc):
                            raise

                    def pulse(peer=peer, heartbeat_stop=heartbeat_stop):
                        while not heartbeat_stop.is_set():
                            try:
                                ready = runtime.ready()
                                peer.send(
                                    json.dumps(
                                        {"version": VERSION, "type": "ready", "ready": ready}
                                    )
                                )
                                write_status(
                                    config.state_dir,
                                    connected=True,
                                    ready=ready,
                                    client_id=config.client_id,
                                )
                            except (WebSocketException, OSError):
                                break
                            if stop.is_set():
                                peer.close(1001, "Client stopping")
                                break
                            heartbeat_stop.wait(1)

                    heartbeat = threading.Thread(target=pulse, daemon=True)
                    heartbeat.start()
                    delay = 1
                    while not stop.is_set():
                        runtime.ready()
                        try:
                            raw = peer.recv(timeout=1)
                        except TimeoutError:
                            continue
                        message = json.loads(raw)
                        if message.get("version") != VERSION or message.get("type") != "request":
                            raise ValueError("Invalid server request")
                        response = dispatcher.execute(message)
                        peer.send(
                            json.dumps(
                                {
                                    **response,
                                    "version": VERSION,
                                    "type": "response",
                                    "id": message["id"],
                                }
                            )
                        )
            except (WebSocketException, OSError, ValueError, KeyError, Unconfirmed) as exc:
                # Authenticated preview URLs and prompts must not appear in diagnostics.
                log.warning("Server connection unavailable (%s)", type(exc).__name__)
            finally:
                heartbeat_stop.set()
                if heartbeat:
                    heartbeat.join(timeout=3)
                write_status(
                    config.state_dir, connected=False, ready=False, client_id=config.client_id
                )
            if stop.wait(delay):
                break
            delay = min(delay * 2, 30)
    finally:
        if control is not None:
            control.close()
        runtime.shutdown()
