"""Send to an existing Conductor chat through the macOS Accessibility UI."""

from __future__ import annotations

import fcntl
import hashlib
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from .db import ConductorDB
from .journal import Unconfirmed


class AccessibilityRejected(RuntimeError):
    """The UI operation stopped before pressing Send."""


class AccessibilityUnconfirmed(Unconfirmed):
    """Send may have executed. Only reconcile the original attempt."""


def reveal_url(wid, sid):
    return "conductor://workspace?" + urlencode({"id": wid, "session": sid})


def _exact_target(url, project_id, wid, sid):
    parsed = urlsplit(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    return (
        parsed.scheme == "tauri"
        and parsed.netloc == "localhost"
        and parsed.path == f"/project/{project_id}/workspace/{wid}"
        and query.get("activeTabType") == ["session"]
        and query.get("sessionId") == [sid]
    )


class _Composer:
    def __init__(self):
        # Keep this module usable for receipt reconciliation on hosts without AX.
        from .inspector import Inspector, attr, walk

        self.attr, self.walk = attr, walk
        self.app = Inspector()

    def open(self, project_id, wid, sid):
        if self.app.unattended():
            raise AccessibilityRejected("The Mac desktop is unavailable")
        self.app.connect()
        self.app.expose_renderer("Conductor chat Accessibility is unavailable")
        if self._area(project_id, wid, sid) is None:
            raise AccessibilityRejected("Select the requested Conductor chat before sending")

    def _area(self, project_id, wid, sid):
        if self.app.unattended() or self.app.focused_pid() != self.app.pid:
            return None
        window = self.attr(self.app.app, "AXFocusedWindow")
        if window is None:
            return None
        candidate = self.app.find(window, role="AXWebArea")
        if candidate is None:
            return None
        raw = self.attr(candidate, "AXURL")
        if raw is None:
            return None
        url = raw.absoluteString() if hasattr(raw, "absoluteString") else str(raw)
        return candidate if _exact_target(url, project_id, wid, sid) else None

    def view(self, project_id, wid, sid):
        editor, button, draft, attachments = self._inspect(project_id, wid, sid)
        if attachments:
            raise AccessibilityRejected("The Conductor composer has staged attachments")
        return editor, button, draft

    def provision_view(self, project_id, wid, sid, marker_name):
        editor, button, draft, attachments = self._inspect(project_id, wid, sid)
        if attachments and (
            len(attachments) != 1 or f"Remove {marker_name}" not in attachments[0][1]
        ):
            raise AccessibilityRejected("The Conductor composer contains other attachments")
        marker = attachments[0][0] if attachments else None
        expected = f"\n{marker_name} " if marker is not None else ""
        if draft != expected:
            raise AccessibilityRejected("The Conductor composer has an unsent draft")
        if marker is not None and not self.enabled(marker):
            raise AccessibilityRejected("The Conductor plan attachment cannot be removed")
        if marker is None and self.enabled(button):
            raise AccessibilityRejected("The empty Conductor composer has an enabled Send button")
        return editor, marker

    def _inspect(self, project_id, wid, sid):
        area = self._area(project_id, wid, sid)
        if area is None:
            raise AccessibilityRejected("Conductor focus or selected chat changed")
        groups = [
            e
            for e in self.walk(area)
            if self.attr(e, "AXRole") == "AXGroup" and self.attr(e, "AXDescription") == "composer"
        ]
        if len(groups) != 1:
            raise AccessibilityRejected("Conductor chat has no unique composer")
        composer = groups[0]
        editors, buttons, attachments = [], [], []
        for element in self.walk(composer):
            role = self.attr(element, "AXRole")
            if role == "AXTextArea":
                editors.append(element)
            elif role == "AXButton":
                labels = [
                    str(self.attr(element, key) or "") for key in ("AXTitle", "AXDescription")
                ]
                if any(label.startswith("Remove ") for label in labels):
                    attachments.append((element, labels))
                if any(label.startswith("Send message") for label in labels):
                    buttons.append(element)
        if len(editors) != 1 or len(buttons) != 1:
            raise AccessibilityRejected("Conductor chat has no unique editor and Send button")
        editor, button = editors[0], buttons[0]
        draft = self.attr(editor, "AXValue")
        if not isinstance(draft, str):
            raise AccessibilityRejected("Conductor draft could not be read")
        if self._placeholder(editor, button, draft):
            draft = ""
        if self._area(project_id, wid, sid) != area:
            raise AccessibilityRejected("Conductor focus or selected chat changed")
        return editor, button, draft, attachments

    def _placeholder(self, editor, button, draft):
        label = self.attr(editor, "AXTitle")
        if (
            label not in ("What do you want to work on?", "Add a follow up")
            or self.attr(editor, "AXDescription") != label
            or draft not in (label, label + "\n")
            or self.attr(button, "AXEnabled") is not False
        ):
            return False
        node = editor
        for _ in range(8):
            children = self.attr(node, "AXChildren") or []
            if len(children) != 1:
                return False
            node = children[0]
            role = self.attr(node, "AXRole")
            if role == "AXStaticText":
                return self.attr(node, "AXValue") == label
            if role != "AXGroup":
                return False
        return False

    def enter(self, editor, prompt, confirm):
        current, _, draft = confirm()
        if current != editor or draft:
            raise AccessibilityRejected("Conductor editor or draft changed")
        self.app.set(editor, "AXValue", prompt)

    def enabled(self, button):
        return self.attr(button, "AXEnabled") is True

    def press(self, button):
        self.app.press(button)


class AccessibilityDelivery:
    """Journal one possible AXPress per message ID, then reconcile through SQLite."""

    def __init__(self, config, ax=None, *, receipt_timeout=8):
        self.config = config
        self.db = ConductorDB(config.conductor_db)
        self.ax = ax
        self.receipt_timeout = receipt_timeout
        config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = config.state_dir / "accessibility-delivery.sqlite"
        self.lock_path = config.state_dir / "accessibility-delivery.lock"
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS attempts (
                    message_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    prompt_digest TEXT NOT NULL,
                    cursor INTEGER NOT NULL,
                    native_message_id TEXT,
                    turn_id TEXT,
                    phase TEXT NOT NULL DEFAULT 'pressing',
                    UNIQUE (session_id, native_message_id)
                )
            """)
            if "phase" not in {row["name"] for row in conn.execute("PRAGMA table_info(attempts)")}:
                conn.execute(
                    "ALTER TABLE attempts ADD COLUMN phase TEXT NOT NULL DEFAULT 'pressing'"
                )

    def _connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous = FULL")
        return conn

    def _attempt(self, message_id):
        with closing(self._connect()) as conn:
            return conn.execute(
                "SELECT * FROM attempts WHERE message_id = ?", (message_id,)
            ).fetchone()

    def attempt_phase(self, sid, message_id):
        attempt = self._attempt(message_id)
        if attempt is None or attempt["session_id"] != sid:
            return None
        return "settled" if attempt["native_message_id"] else attempt["phase"]

    def receipt(self, sid, message_id):
        attempt = self._attempt(message_id)
        if attempt is None or attempt["session_id"] != sid or not attempt["native_message_id"]:
            return None
        return {
            "message_id": message_id,
            "native_message_id": attempt["native_message_id"],
            "turn_id": attempt["turn_id"],
        }

    def _target(self, wid, sid):
        workspace = self.db.workspace(wid)
        repos = self.db.query("SELECT id FROM repos WHERE root_path = ?", (str(self.config.repo),))
        session = self.db.session(sid)
        repository_id = workspace.get("repository_id")
        project_id = workspace.get("project_id") or repository_id
        workspace_path = workspace.get("workspace_path")
        if (
            len(repos) != 1
            or repository_id != repos[0]["id"]
            or not workspace_path
            or not Path(workspace_path)
            .resolve()
            .is_relative_to(self.config.workspace_root.resolve())
            or workspace["state"] != "ready"
            or workspace.get("hosting_server_url") not in (None, "", "/")
            or session["workspace_id"] != wid
            or session.get("closed_at")
        ):
            raise AccessibilityRejected(
                "Chat is not a local workspace in the configured repository"
            )
        if session["status"] != "idle" or session.get("queue_paused_at"):
            raise AccessibilityRejected("Accessibility delivery requires an idle, unpaused chat")
        tables = {
            row["name"]
            for row in self.db.query(
                "SELECT name FROM sqlite_master WHERE name IN ('attachments','session_messages_outbox')"
            )
        }
        if "attachments" in tables and self.db.query(
            "SELECT 1 FROM attachments WHERE session_id=? AND is_draft=1 LIMIT 1", (sid,)
        ):
            raise AccessibilityRejected("The Conductor composer has staged attachments")
        if self.db.query(
            "SELECT 1 FROM session_messages WHERE session_id=? AND role='user' "
            "AND sent_at IS NULL AND cancelled_at IS NULL LIMIT 1",
            (sid,),
        ) or (
            "session_messages_outbox" in tables
            and self.db.query(
                "SELECT 1 FROM session_messages_outbox WHERE session_id=? "
                "AND state IN ('waiting','uploading','ready','sending') LIMIT 1",
                (sid,),
            )
        ):
            raise AccessibilityRejected("The Conductor chat already has queued work")
        return project_id, wid, sid

    def _track(self, wid, sid, message_id, digest, cursor):
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO attempts (message_id, workspace_id, session_id, prompt_digest, "
                "cursor, phase) VALUES (?, ?, ?, ?, ?, 'staging')",
                (message_id, wid, sid, digest, cursor),
            )

    def _set_phase(self, message_id, phase):
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE attempts SET phase=? WHERE message_id=?", (phase, message_id))

    def _reconcile(self, sid, message_id, prompt, cursor, *, wait=True):
        deadline = time.monotonic() + self.receipt_timeout
        while True:
            rows = self.db.query(
                "SELECT id, turn_id, sent_at, cancelled_at FROM session_messages "
                "WHERE session_id=? AND rowid>? "
                "AND role='user' AND content=? LIMIT 2",
                (sid, cursor, prompt),
            )
            if len(rows) > 1:
                raise AccessibilityUnconfirmed("Multiple messages match the Accessibility send")
            if rows and rows[0]["cancelled_at"] is not None:
                raise AccessibilityUnconfirmed("Conductor cancelled the matching staged message")
            if rows and rows[0]["turn_id"] and rows[0]["sent_at"] is not None:
                row = rows[0]
                try:
                    with closing(self._connect()) as conn, conn:
                        conn.execute(
                            "UPDATE attempts SET native_message_id=?, turn_id=? WHERE message_id=?",
                            (row["id"], row["turn_id"], message_id),
                        )
                except sqlite3.IntegrityError as exc:
                    raise AccessibilityUnconfirmed(
                        "Conductor message already matched a send"
                    ) from exc
                return self.receipt(sid, message_id)
            if not wait:
                if rows or self.db.pending(sid, prompt):
                    raise AccessibilityUnconfirmed(
                        "Conductor is still processing the staged message"
                    )
                return None
            if time.monotonic() >= deadline:
                raise AccessibilityUnconfirmed("Accessibility send outcome is unconfirmed")
            time.sleep(0.1)

    @contextmanager
    def _locked(self):
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "w"):
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield

    def _matching_attempt(self, wid, sid, message_id, digest):
        attempt = self._attempt(message_id)
        if attempt is not None and (wid, sid, digest) != (
            attempt["workspace_id"],
            attempt["session_id"],
            attempt["prompt_digest"],
        ):
            raise ValueError("Accessibility message identity reused with different arguments")
        return attempt

    def reconcile(self, wid, sid, prompt, *, message_id):
        """Record fresh SQLite evidence without accessing the Conductor UI."""
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        with self._locked():
            attempt = self._matching_attempt(wid, sid, message_id, digest)
            if attempt is None:
                return None
            return self.receipt(sid, message_id) or self._reconcile(
                sid, message_id, prompt, attempt["cursor"], wait=False
            )

    def send(self, wid, sid, prompt, *, message_id):
        if not message_id or not prompt.strip():
            raise ValueError("Accessibility delivery requires a message ID and nonempty prompt")
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        with self._locked():
            attempt = self._matching_attempt(wid, sid, message_id, digest)
            if attempt is not None:
                cursor = attempt["cursor"]
                receipt = self.receipt(sid, message_id) or self._reconcile(
                    sid, message_id, prompt, cursor, wait=attempt["phase"] == "pressing"
                )
                if receipt:
                    return receipt
            else:
                with closing(self._connect()) as conn:
                    unresolved = conn.execute(
                        "SELECT 1 FROM attempts WHERE session_id=? AND native_message_id IS NULL",
                        (sid,),
                    ).fetchone()
                if unresolved:
                    raise AccessibilityUnconfirmed("Resolve the previous Accessibility send first")
            target = self._target(wid, sid)
            ax = self.ax or _Composer()
            ax.open(*target)

            def confirm():
                return ax.view(*target)

            # AX may append a structural newline. The receipt still requires exact content.
            staged_values = (prompt, prompt + "\n")
            editor, button, draft = confirm()
            if draft and (attempt is None or draft not in staged_values):
                raise AccessibilityRejected("The Conductor composer has an unsent draft")
            if not draft and ax.enabled(button):
                raise AccessibilityRejected(
                    "The empty Conductor composer has an enabled Send button"
                )
            if attempt is None:
                cursor = self.db.cursor(sid)
                self._track(wid, sid, message_id, digest, cursor)
            if not draft:
                receipt = self._reconcile(sid, message_id, prompt, cursor, wait=False)
                if receipt:
                    return receipt
                ax.enter(editor, prompt, confirm)
            deadline = time.monotonic() + 3
            while True:
                self._target(wid, sid)
                current, button, draft = confirm()
                if current == editor and draft in staged_values and ax.enabled(button):
                    break
                if (
                    current != editor
                    or draft
                    and draft not in staged_values
                    or time.monotonic() >= deadline
                ):
                    raise AccessibilityRejected("Conductor did not confirm the staged message")
                time.sleep(0.1)
            receipt = self._reconcile(sid, message_id, prompt, cursor, wait=False)
            if receipt:
                return receipt
            self._set_phase(message_id, "pressing")
            try:
                self._target(wid, sid)
                current, final_button, draft = confirm()
                if (
                    current != editor
                    or final_button != button
                    or draft not in staged_values
                    or not ax.enabled(button)
                ):
                    raise AccessibilityRejected("Conductor composer changed before Send")
            except AccessibilityRejected:
                self._set_phase(message_id, "staging")
                raise
            try:
                ax.press(button)
            except RuntimeError:
                # AX may time out after performing the action.
                pass
            return self._reconcile(sid, message_id, prompt, cursor)
