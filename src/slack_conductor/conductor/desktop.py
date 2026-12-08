"""Drive the stock Conductor composer and read its native transcript."""

import subprocess
import threading
from contextlib import ExitStack, contextmanager, nullcontext

from ..runtime import Unsupported
from .accessibility import (
    AccessibilityDelivery,
    AccessibilityPasteRejected,
    AccessibilityRejected,
    AccessibilitySteerExpired,
    AccessibilityWaiting,
    chat_target,
    reveal_url,
)
from .db import ConductorDB
from .desktop_models import select_model
from .journal import Journal, Unconfirmed
from .models import model_id
from .native import Conductor, identity
from .process import incarnation
from .provisioning import AccessibilityProvisioning
from .session_runtime import ConductorRuntime


def _visible_chat(inspector, *, composer=False):
    from .inspector import attr

    window = attr(inspector.app, "AXFocusedWindow")
    if window is None:
        return None
    area = inspector.find(window, role="AXWebArea")
    if area is None:
        return None
    selected = chat_target(str(attr(area, "AXURL") or ""))
    if selected is None:
        return None
    if composer and inspector.find(area, role="AXGroup", description="composer") is None:
        return None
    return selected[1:]


@contextmanager
def selected_chat(wid, sid, *, staging=None):
    from .inspector import Inspector

    app = Inspector()
    if app.unattended():
        raise Unsupported("Unlock the Mac to send through the Conductor composer")
    app.connect()
    previous_app = app.focused_pid()
    previous_chat = _visible_chat(app)
    target = (wid, sid)
    switched = previous_chat != target
    try:
        if switched:
            subprocess.run(["/usr/bin/open", "-g", reveal_url(wid, sid)], check=True, timeout=5)
        app.wait(
            lambda: _visible_chat(app, composer=True) == target,
            "Conductor did not load the requested chat composer",
            timeout=8,
        )
        yield
    finally:
        if switched and _visible_chat(app) == target:
            # Keep the chat reachable while this operation owns a staging intent.
            if previous_chat and previous_chat != target and not (staging and staging()):
                subprocess.run(
                    ["/usr/bin/open", "-g", reveal_url(*previous_chat)], timeout=5, check=False
                )
            if previous_app and previous_app != app.pid:
                app.activate(previous_app, only_if=app.pid)


class DesktopDB(ConductorDB):
    def __init__(self, path, delivery, activity):
        super().__init__(path)
        self.delivery = delivery
        self.activity = activity

    def pickup_message(self, sid, message_id):
        receipt = self.delivery.receipt(sid, message_id)
        return super().pickup_message(sid, receipt["native_message_id"] if receipt else message_id)

    def session(self, sid):
        from .desktop_state import persisted_idle

        row = super().session(sid)
        return self.activity.snapshot(
            row, persisted=lambda current: persisted_idle(self, row, current)
        )


class Desktop:
    """Host operations exposed by the ordinary composer on an unlocked Mac."""

    validate = Conductor.validate

    def __init__(self, config):
        from .ui_observation import DesktopActivity

        self.config = config
        self.delivery = AccessibilityDelivery(config, reselect=self._reselect)
        self.provision = AccessibilityProvisioning(config)
        self.db = DesktopDB(config.conductor_db, self.delivery, DesktopActivity())
        self.legacy = Journal(config.state_dir / "native.sqlite")
        # Slack and the local CLI can call this runtime from different threads.
        self.composer_lock = threading.Lock()

    def ready(self):
        import ApplicationServices as AX

        return bool(incarnation() and AX.AXIsProcessTrusted())

    def start(self, bindings):
        pass

    def close(self):
        pass

    @contextmanager
    def _reselect(self, wid, sid, message_id):
        with ExitStack() as stack:
            try:
                stack.enter_context(
                    selected_chat(
                        wid,
                        sid,
                        staging=lambda: self.delivery.attempt_phase(sid, message_id) == "staging",
                    )
                )
            except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
                raise AccessibilityRejected("Could not reopen the original Conductor chat") from exc
            yield

    def new_workspace(self, key):
        old_id = identity("workspace:" + key)
        if self.legacy.command("create:" + old_id):
            raise Unconfirmed("A workspace creation is already recorded on the native transport")
        with self.composer_lock:
            result = self.provision.create(key)
        return self.validate(result["workspace_id"], result["session_id"])

    def send(self, wid, sid, prompt, options, *, message_id):
        self.validate(wid, sid)
        try:
            receipt = self.delivery.reconcile(wid, sid, prompt, message_id=message_id)
        except (AccessibilityPasteRejected, AccessibilitySteerExpired) as exc:
            raise Unsupported(str(exc)) from exc
        if receipt or self.db.pickup_message(sid, message_id):
            return ""
        if self.legacy.command("send:" + message_id):
            raise Unconfirmed("A native send already owns this message")
        phase = self.delivery.attempt_phase(sid, message_id)
        if phase == "pressing":
            raise Unconfirmed("Waiting for the original composer send receipt")
        current = ConductorDB.session(self.db, sid)
        if current["status"] == "waiting":
            raise Unconfirmed(str(AccessibilityWaiting()))
        if current["status"] in {
            "needs_user_input",
            "needs_user_permission",
            "needs_plan_response",
        }:
            raise Unsupported(
                "Respond to the pending request in Conductor before sending a message"
            )
        steer = options.get("send_mode") == "steer"
        if current["status"] == "working" and not steer:
            raise Unconfirmed("Waiting for the current Conductor turn to finish")
        if current["status"] not in {"idle", "working"}:
            raise Unsupported("The Conductor composer cannot send in this chat state")
        steer_turn = self.db.latest_turn(sid) if current["status"] == "working" else None
        if current["status"] == "working" and not steer_turn:
            raise Unconfirmed("Conductor has no identifiable active turn")
        desired = model_id(options["model"])
        fresh = not self.db.has_user_messages(sid)
        warning = "" if current["model"] == desired else f"Session is using {current['model']}"
        try:
            selection = (
                nullcontext()
                if phase
                else selected_chat(
                    wid,
                    sid,
                    staging=lambda: self.delivery.attempt_phase(sid, message_id) == "staging",
                )
            )
            with self.composer_lock, selection:
                self.provision.prepare_first_delivery(wid, sid)
                if fresh and not phase:
                    warning = select_model(self.config, wid, sid, options)
                self.delivery.send(wid, sid, prompt, message_id=message_id, steer_turn=steer_turn)
        except (AccessibilityPasteRejected, AccessibilitySteerExpired) as exc:
            raise Unsupported(str(exc)) from exc
        except AccessibilityWaiting as exc:
            raise Unconfirmed(str(exc)) from exc
        except AccessibilityRejected as exc:
            if self.delivery.attempt_phase(sid, message_id) == "staging":
                try:
                    if self.delivery.reconcile(wid, sid, prompt, message_id=message_id):
                        return warning
                except AccessibilitySteerExpired as expired:
                    raise Unsupported(str(expired)) from expired
                # A retry can reconcile the original attempt or finish staging.
                raise Unconfirmed(str(exc)) from exc
            raise Unsupported(str(exc)) from exc
        return warning

    def reveal(self, wid, sid, *, command_id=None):
        self.validate(wid, sid)
        url = reveal_url(wid, sid)
        with self.composer_lock:
            subprocess.run(["/usr/bin/open", url], check=True, timeout=5)
        return {"url": url}

    def archive(self, wid, sid, *, command_id=None):
        with self.composer_lock:
            workspace = self.db.workspace(wid)
            if workspace["state"] == "archived":
                return
            self.validate(wid, sid)
            if workspace["state"] == "ready":
                from .desktop_archive import press_archive

                press_archive(workspace)
            elif workspace["state"] != "archiving":
                raise Unsupported(f"Cannot archive a workspace in state {workspace['state']}")
            from .inspector import Inspector

            Inspector.wait(
                lambda: self.db.workspace(wid)["state"] == "archived",
                Unsupported(
                    "Close is unconfirmed. Check the archive in Conductor, then retry [close]."
                ),
                timeout=10,
            )


class DesktopRuntime(ConductorRuntime):
    def _inventory_session(self, session_id, workspace):
        if workspace["state"] == "archived":
            # Archived workspaces cannot have live activity in the sidebar.
            return ConductorDB.session(self.native.db, session_id)
        return super()._inventory_session(session_id, workspace)

    def _receipt_wait_reason(self, wid, sid, prompt):
        return self.native.delivery.wait_reason(wid, sid, prompt)

    def bind(self, bindings):
        self.receipts.bind(bindings)

    def probe(self):
        probe = super().probe()
        probe["configuration"] = {
            "models": list(self.config.models.values()),
            "effort": False,
            "fast": False,
        }
        probe["configuration_policy"] = "desktop_session_settings"
        probe["response_kinds"] = []
        return probe
