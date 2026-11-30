"""Drive the stock Conductor composer and read its native transcript."""

import subprocess
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

from ..runtime import Unsupported
from .accessibility import AccessibilityDelivery, AccessibilityRejected, reveal_url
from .db import ConductorDB
from .journal import Journal, Unconfirmed
from .models import model_id
from .native import Conductor, identity
from .process import incarnation
from .provisioning import AccessibilityProvisioning
from .session_runtime import ConductorRuntime


def _visible_chat(inspector):
    from .inspector import attr

    area = inspector.find(role="AXWebArea")
    if area is None:
        return None
    parsed = urlsplit(str(attr(area, "AXURL") or ""))
    parts = parsed.path.split("/")
    query = parse_qs(parsed.query)
    sessions = query.get("sessionId", [])
    if (parsed.scheme, parsed.netloc) != ("tauri", "localhost") or len(parts) != 5:
        return None
    if parts[1] != "project" or parts[3] != "workspace" or query.get("activeTabType") != ["session"] or len(sessions) != 1:
        return None
    return parts[4], sessions[0]


@contextmanager
def selected_chat(wid, sid):
    from .inspector import Inspector

    app = Inspector()
    if app.unattended():
        raise Unsupported("Unlock the Mac to send through the Conductor composer")
    app.connect()
    previous_app = app.focused_pid()
    previous_chat = _visible_chat(app)
    target = (wid, sid)
    switched = previous_chat != target or previous_app != app.pid
    try:
        if switched:
            subprocess.run(["/usr/bin/open", reveal_url(wid, sid)], check=True, timeout=5)
            app.wait(lambda: _visible_chat(app) == target and app.focused_pid() == app.pid,
                     "Conductor did not select the requested chat", timeout=6)
        yield
    finally:
        if switched and app.focused_pid() == app.pid and _visible_chat(app) == target:
            if previous_chat and previous_chat != target:
                subprocess.run(["/usr/bin/open", reveal_url(*previous_chat)], timeout=5, check=False)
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
        row = super().session(sid)
        return self.activity.snapshot(row)


class Desktop:
    """Host operations exposed by the ordinary composer on an unlocked Mac."""

    validate = Conductor.validate

    def __init__(self, config):
        from .ui_observation import DesktopActivity

        self.config = config
        self.delivery = AccessibilityDelivery(config)
        self.provision = AccessibilityProvisioning(config)
        self.db = DesktopDB(config.conductor_db, self.delivery, DesktopActivity())
        self.legacy = Journal(config.state_dir / "native.sqlite")

    def ready(self):
        import ApplicationServices as AX

        return bool(incarnation() and AX.AXIsProcessTrusted())

    def start(self, bindings):
        pass

    def close(self):
        pass

    def new_workspace(self, key):
        old_id = identity("workspace:" + key)
        if self.legacy.command("create:" + old_id):
            raise Unconfirmed("A workspace creation is already recorded on the native transport")
        result = self.provision.create(key)
        return self.validate(result["workspace_id"], result["session_id"])

    def send(self, wid, sid, prompt, options, *, message_id):
        self.validate(wid, sid)
        if self.db.pickup_message(sid, message_id):
            return ""
        if self.legacy.command("send:" + message_id):
            raise Unconfirmed("A native send already owns this message")
        current = ConductorDB.session(self.db, sid)
        if current["status"] != "idle":
            raise Unsupported("The Conductor composer can accept a follow-up once the chat is idle")
        desired = model_id(options["model"])
        if desired and desired != current["model"] and not self.db.has_user_messages(sid):
            raise Unsupported(f"The new chat opened with {current['model']}. Select the requested model in Conductor before sending.")
        try:
            with selected_chat(wid, sid):
                self.provision.prepare_first_delivery(wid, sid)
                self.delivery.send(wid, sid, prompt, message_id=message_id)
        except AccessibilityRejected as exc:
            raise Unsupported(str(exc)) from exc
        return "" if current["model"] == desired else f"Session is using {current['model']}"

    def reveal(self, wid, sid, *, command_id=None):
        self.validate(wid, sid)
        url = reveal_url(wid, sid)
        subprocess.run(["/usr/bin/open", url], check=True, timeout=5)
        return {"url": url}

    def archive(self, wid, sid, *, command_id=None):
        raise Unsupported("Archive this workspace in Conductor")


class DesktopRuntime(ConductorRuntime):
    def bind(self, bindings):
        self.receipts.bind(bindings)

    def probe(self):
        probe = super().probe()
        probe["capabilities"].update(steer=False, queue=False, close_session=False)
        probe["configuration"] = {"models": [], "effort": False, "fast": False}
        probe["configuration_policy"] = "desktop_session_settings"
        probe["response_kinds"] = []
        return probe
