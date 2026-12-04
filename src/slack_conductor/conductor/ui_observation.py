"""Read the desktop sidebar without focusing the window or changing selection."""

import threading
import time
from urllib.parse import urlsplit

from .process import incarnation


def sidebar_statuses():
    from .inspector import Inspector, attr

    inspector = Inspector()
    import ApplicationServices as AX

    current = incarnation()
    if not current or not AX.AXIsProcessTrusted():
        return {}
    inspector.pid = int(current.split(":", 1)[0])
    inspector.app = AX.AXUIElementCreateApplication(inspector.pid)
    if inspector.unattended():
        return {}
    inspector.request_renderer_accessibility()
    window = inspector.window()
    if window is None:
        return {}
    statuses = {}
    for wid, element in workspace_links(window):
        icons = list(attr(element, "AXChildren") or [])
        labels = set()
        while icons:
            icon = icons.pop()
            if attr(icon, "AXRole") == "AXImage":
                labels.update(
                    label.strip()
                    for label in str(
                        attr(icon, "AXDescription") or attr(icon, "AXTitle") or ""
                    ).split(";")
                )
            else:
                icons.extend(attr(icon, "AXChildren") or [])
        statuses[wid] = labels
    return statuses


def workspace_links(window):
    from .inspector import attr

    pending = [window]
    count = 0
    while pending and count < 1800:
        element = pending.pop()
        count += 1
        role = attr(element, "AXRole")
        if role == "AXLink":
            url = urlsplit(str(attr(element, "AXURL") or ""))
            parts = url.path.split("/")
            if (
                url.scheme == "tauri"
                and url.netloc == "localhost"
                and len(parts) == 5
                and parts[1] == "project"
                and parts[3] == "workspace"
            ):
                yield parts[4], element
            continue
        # Transcript text and the composer do not carry sidebar workspace status.
        if role in ("AXStaticText", "AXTextArea", "AXTabGroup", "AXButton", "AXPopUpButton"):
            continue
        children = attr(element, "AXChildren") or []
        # The workspace has a tab group, followed by the chat transcript. Its
        # sibling sidebar precedes this region and contains all workspace links.
        if any(attr(child, "AXRole") == "AXTabGroup" for child in children):
            continue
        pending.extend(reversed(children))


class DesktopActivity:
    def __init__(self, read=sidebar_statuses, process=incarnation, clock=time.monotonic):
        self.read, self.process, self.clock = read, process, clock
        self.lock = threading.Lock()
        self.identity = None
        self.statuses = {}
        self.refresh_at = 0

    def snapshot(self, session, *, persisted=None):
        current = self.process()
        with self.lock:
            now = self.clock()
            if current != self.identity or now >= self.refresh_at:
                self.identity = current
                self.refresh_at = now + 1.5
                try:
                    self.statuses = self.read() if current else {}
                except (OSError, RuntimeError):
                    self.statuses = {}
            labels = self.statuses.get(session["workspace_id"], set())
        status = session["status"]
        if current and labels:
            if status == "working" or "Working" in labels:
                return {
                    **session,
                    "status": "working",
                    "runtime": {"activity": "working", "instance_id": current},
                }
            if "Waiting for background tasks" in labels:
                return {
                    **session,
                    "status": "waiting",
                    "runtime": {"activity": "waiting", "instance_id": current},
                }
            if status in {"needs_user_input", "needs_user_permission", "needs_plan_response"}:
                return session
            # Conductor combines live activity, git state and unread in the
            # accessible image label. Only an entirely resting label set counts.
            resting = {
                "Ready",
                "Unread",
                "Local workspace",
                "Merged",
                "In merge queue",
                "Ready to merge",
                "Draft pull request",
                "Merge conflict",
                "Checks failing",
                "Checks running",
                "Pull request open",
            }
            if status == "idle" and labels <= resting:
                return {**session, "runtime": {"activity": "idle", "instance_id": current}}
        if (
            current
            and not labels
            and status == "idle"
            and persisted is not None
            and persisted(current)
            and self.process() == current
        ):
            return {**session, "runtime": {"activity": "idle", "instance_id": current}}
        return {**session, "status": "reconnecting"}
