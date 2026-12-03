"""Send to an existing Conductor chat through the macOS Accessibility UI."""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import sqlite3
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from ..runtime import CONDUCTOR_CHAT_SELECTION
from .db import ConductorDB
from .journal import Unconfirmed


class AccessibilityRejected(RuntimeError):
    """The UI operation stopped before pressing Send."""


class AccessibilityPasteRejected(AccessibilityRejected):
    def __init__(self):
        super().__init__(
            "Flotilla could not safely use the Mac clipboard. Copy ordinary text, inspect "
            "the Conductor draft, and send a new message if needed."
        )


class _ClipboardUnavailable(AccessibilityPasteRejected):
    """No paste has been attempted and the clipboard has not been modified."""


class AccessibilityWaiting(AccessibilityRejected):
    def __init__(self):
        super().__init__("Waiting for Conductor to finish background work or resume the turn")


class AccessibilityChatSelection(AccessibilityRejected):
    def __init__(self):
        super().__init__("Select the original Conductor chat to finish sending")


class AccessibilitySteerExpired(AccessibilityRejected):
    def __init__(self):
        super().__init__(
            "The Conductor turn ended before steering. Review the draft in Conductor, "
            "then send a new message if it is still needed."
        )


class AccessibilityUnconfirmed(Unconfirmed):
    """Send may have executed. Only reconcile the original attempt."""


def reveal_url(wid, sid):
    return "conductor://workspace?" + urlencode({"id": wid, "session": sid})


def _exact_target(url, project_id, wid, sid):
    return chat_target(url) == (project_id, wid, sid)


def chat_target(url):
    parsed = urlsplit(url)
    parts = parsed.path.split("/")
    query = parse_qs(parsed.query, keep_blank_values=True)
    sessions = query.get("sessionId", [])
    if (
        (parsed.scheme, parsed.netloc) == ("tauri", "localhost")
        and len(parts) == 5
        and parts[1] == "project"
        and parts[3] == "workspace"
        and parts[2]
        and parts[4]
        and query.get("activeTabType") == ["session"]
        and len(sessions) == 1
        and sessions[0]
    ):
        return parts[2], parts[4], sessions[0]
    return None


@contextmanager
def _clipboard_text(text):
    from AppKit import (
        NSPasteboard,
        NSPasteboardContentsCurrentHostOnly,
        NSPasteboardItem,
        NSPasteboardTypeString,
    )

    board = NSPasteboard.generalPasteboard()
    initial = board.changeCount()
    protected = {
        "org.nspasteboard.ConcealedType",
        "org.nspasteboard.TransientType",
        "com.agilebits.onepassword",
        "com.typeit4me.clipping",
        "de.petermaurer.TransientPasteboardType",
    }
    existing = [(item, tuple(item.types())) for item in board.pasteboardItems() or []]
    if any(protected.intersection(kinds) for _, kinds in existing):
        raise _ClipboardUnavailable()
    previous = []
    for item, kinds in existing:
        snapshot = NSPasteboardItem.alloc().init()
        for kind in kinds:
            data = item.dataForType_(kind)
            if data is None or not snapshot.setData_forType_(data, kind):
                raise _ClipboardUnavailable()
        previous.append(snapshot)
    value = NSPasteboardItem.alloc().init()
    if not (
        value.setString_forType_(text, NSPasteboardTypeString)
        and value.setData_forType_(b"", "org.nspasteboard.ConcealedType")
        and value.setData_forType_(b"", "org.nspasteboard.TransientType")
    ):
        raise _ClipboardUnavailable()
    if board.changeCount() != initial:
        raise _ClipboardUnavailable()
    owned = board.prepareForNewContentsWithOptions_(NSPasteboardContentsCurrentHostOnly)

    def verify():
        if board.changeCount() != owned:
            raise AccessibilityPasteRejected()

    try:
        verify()
        if not board.writeObjects_([value]):
            raise AccessibilityPasteRejected()
        verify()
        yield verify
    finally:
        if board.changeCount() == owned:
            restored = board.prepareForNewContentsWithOptions_(NSPasteboardContentsCurrentHostOnly)
            if previous and board.changeCount() == restored and not board.writeObjects_(previous):
                raise AccessibilityPasteRejected()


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
        if self._area(project_id, wid, sid, detect_other_chat=True) is None:
            raise AccessibilityRejected("Select the requested Conductor chat before sending")

    def _area(self, project_id, wid, sid, *, detect_other_chat=False):
        # AX actions target these specific controls. Another foreground app can
        # keep keyboard focus while we verify Conductor's own selected window.
        if self.app.unattended():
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
        if _exact_target(url, project_id, wid, sid):
            return candidate
        if detect_other_chat and chat_target(url) is not None:
            raise AccessibilityChatSelection()
        return None

    def view(self, project_id, wid, sid, *, busy=False):
        editor, button, draft, attachments = self._inspect(project_id, wid, sid, busy=busy)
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

    def _inspect(self, project_id, wid, sid, *, busy=False):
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
        if len(editors) != 1 or len(buttons) > 1 or (not busy and not buttons):
            raise AccessibilityRejected("Conductor chat has no unique editor and Send button")
        editor, button = editors[0], buttons[0] if buttons else None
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
            or (button is not None and self.attr(button, "AXEnabled") is not False)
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
        if "\n" not in prompt:
            self.app.set(editor, "AXValue", prompt)
            return None
        return self._paste(editor, prompt, confirm)

    def _paste(self, editor, prompt, confirm):
        previous = self.app.focused_pid()
        if previous is None:
            raise AccessibilityRejected("The foreground Mac app could not be verified")
        try:
            if previous != self.app.pid:
                self.app.activate(self.app.pid, only_if=previous)

                def activated():
                    foreground = self.app.focused_pid()
                    if foreground not in (previous, self.app.pid):
                        raise AccessibilityRejected("The foreground app changed before paste")
                    return foreground == self.app.pid

                self.app.wait(
                    activated,
                    AccessibilityRejected("Conductor did not become foreground for paste"),
                    timeout=2,
                )
            self.app.set(editor, "AXFocused", True)

            def verify_editor(*, empty=True):
                current, _, draft = confirm()
                if (
                    current != editor
                    or (empty and draft)
                    or not self.attr(editor, "AXFocused")
                    or self.attr(self.app.app, "AXFocusedUIElement") != editor
                    or self.app.focused_pid() != self.app.pid
                ):
                    raise AccessibilityRejected("Conductor editor or focus changed before paste")
                return draft

            verify_editor()
            bar = self.attr(self.app.app, "AXMenuBar")
            edit = self.app.find(bar, role="AXMenuBarItem", title="Edit") if bar else None
            paste = self.app.find(edit, role="AXMenuItem", title="Paste") if edit else None
            if paste is None:
                raise AccessibilityRejected("Conductor does not expose the native Paste control")
            projection = re.sub(r"\n{2,}", "\n", prompt)
            allowed = (prompt, prompt + "\n", projection, projection + "\n")

            def pasted():
                current, button, draft = confirm()
                if current != editor or (draft and draft not in allowed):
                    raise AccessibilityRejected("Conductor did not preserve the pasted text")
                return draft if self.enabled(button) else None

            try:
                with _clipboard_text(prompt) as verify_clipboard:
                    verify_editor()
                    verify_clipboard()
                    self.app.press(paste)
                    draft = self.app.wait(
                        pasted, AccessibilityRejected("Conductor did not confirm the native paste")
                    )
                    verify_clipboard()
                    return draft
            except _ClipboardUnavailable:
                # The general pasteboard still belongs to another app. Enter the
                # original text through the same verified editor without copying it.
                return self._type_multiline(prompt, lambda: verify_editor(empty=False))
        finally:
            if previous != self.app.pid and self.app.focused_pid() == self.app.pid:
                self.app.activate(previous, only_if=self.app.pid)

    def _type_multiline(self, prompt, read_draft):
        if any(ord(char) < 32 and char != "\n" for char in prompt):
            raise AccessibilityPasteRejected()

        def matches(draft, text):
            if not text:
                return draft == ""
            projection = re.sub(r"\n{2,}", "\n", text)
            return draft in (text, projection, text + "\n", projection + "\n")

        expected = ""
        # Eight code points fit in one Quartz event even for surrogate pairs.
        for piece in re.findall(r"\n|[^\n]{1,8}", prompt):
            if not matches(read_draft(), expected):
                raise AccessibilityRejected("The Conductor draft changed during text entry")
            if piece == "\n":
                self.app.soft_return()
            else:
                self.app.type_text(piece)
            expected += piece
            self.app.wait(
                lambda expected=expected: matches(read_draft(), expected),
                AccessibilityRejected("Conductor did not confirm the typed text"),
                timeout=2,
            )
        draft = read_draft()
        if not matches(draft, prompt):
            raise AccessibilityRejected("The Conductor draft changed after text entry")
        return draft

    def enabled(self, button):
        return button is not None and self.attr(button, "AXEnabled") is True

    def press(self, button):
        self.app.press(button)


class AccessibilityDelivery:
    """Journal one possible AXPress per message ID, then reconcile through SQLite."""

    def __init__(self, config, ax=None, *, receipt_timeout=8, reselect=None):
        self.config = config
        self.db = ConductorDB(config.conductor_db)
        self.ax = ax
        self.receipt_timeout = receipt_timeout
        self.reselect = reselect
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
                    expected_turn_id TEXT,
                    UNIQUE (session_id, native_message_id)
                )
            """)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(attempts)")}
            if "phase" not in columns:
                conn.execute(
                    "ALTER TABLE attempts ADD COLUMN phase TEXT NOT NULL DEFAULT 'pressing'"
                )
            if "expected_turn_id" not in columns:
                conn.execute("ALTER TABLE attempts ADD COLUMN expected_turn_id TEXT")
            if "reselection" not in columns:
                conn.execute(
                    "ALTER TABLE attempts ADD COLUMN reselection TEXT NOT NULL DEFAULT 'available'"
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

    def wait_reason(self, wid, sid, prompt):
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        with closing(self._connect()) as conn:
            waiting = conn.execute(
                "SELECT 1 FROM attempts WHERE workspace_id=? AND session_id=? AND prompt_digest=? "
                "AND phase='staging' AND native_message_id IS NULL AND reselection='manual'",
                (wid, sid, digest),
            ).fetchone()
        return CONDUCTOR_CHAT_SELECTION if waiting else None

    def _set_reselection(self, message_id, state):
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE attempts SET reselection=? WHERE message_id=?",
                (state, message_id),
            )

    def _target(self, wid, sid, *, turn_id=None):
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
        if session["status"] == "waiting":
            raise AccessibilityWaiting()
        if turn_id is not None:
            if session["status"] != "working" or self.db.latest_turn(sid) != turn_id:
                raise AccessibilityRejected("The Conductor turn changed before steering")
        elif session["status"] != "idle":
            raise AccessibilityRejected("Accessibility delivery requires an idle chat")
        if session.get("queue_paused_at"):
            raise AccessibilityRejected("Accessibility delivery requires an unpaused chat")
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

    def _track(self, wid, sid, message_id, digest, cursor, turn_id):
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO attempts (message_id, workspace_id, session_id, prompt_digest, "
                "cursor, phase, expected_turn_id) VALUES (?, ?, ?, ?, ?, 'staging', ?)",
                (message_id, wid, sid, digest, cursor, turn_id),
            )

    def _set_phase(self, message_id, phase):
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE attempts SET phase=? WHERE message_id=?", (phase, message_id))

    def _steer_ended(self, sid, turn_id):
        latest = self.db.latest_turn(sid)
        if latest and latest != turn_id:
            return True
        if self.db.session(sid)["status"] != "idle":
            return False
        return bool(
            self.db.query(
                "SELECT 1 FROM session_messages WHERE session_id=? AND turn_id=? AND role='assistant' "
                "AND CASE WHEN json_valid(content) THEN json_extract(content, '$.type') END='result' "
                "LIMIT 1",
                (sid, turn_id),
            )
        )

    def _reconcile(
        self, sid, message_id, prompt, cursor, *, wait=True, turn_id=None, staging=False
    ):
        deadline = time.monotonic() + self.receipt_timeout
        while True:
            rows = self.db.query(
                "SELECT id, turn_id, sent_at, cancelled_at FROM session_messages "
                "WHERE session_id=? AND rowid>? "
                "AND role='user' AND content=? LIMIT 2",
                (sid, cursor, prompt),
            )
            if (
                staging
                and turn_id
                and not any(
                    row["turn_id"] == turn_id
                    and row["sent_at"] is not None
                    and row["cancelled_at"] is None
                    for row in rows
                )
                and self._steer_ended(sid, turn_id)
            ):
                self._set_phase(message_id, "abandoned")
                raise AccessibilitySteerExpired()
            if len(rows) > 1:
                raise AccessibilityUnconfirmed("Multiple messages match the Accessibility send")
            if rows and rows[0]["cancelled_at"] is not None:
                raise AccessibilityUnconfirmed("Conductor cancelled the matching staged message")
            if rows and rows[0]["turn_id"] and rows[0]["sent_at"] is not None:
                row = rows[0]
                if turn_id is not None and row["turn_id"] != turn_id:
                    raise AccessibilityUnconfirmed(
                        "Conductor delivered the steer to a different turn"
                    )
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

    def _attempt_receipt(self, attempt, prompt, *, wait=False):
        if attempt["phase"] == "abandoned":
            raise AccessibilitySteerExpired()
        if attempt["phase"] == "paste_rejected":
            raise AccessibilityPasteRejected()
        sid, message_id = attempt["session_id"], attempt["message_id"]
        return self.receipt(sid, message_id) or self._reconcile(
            sid,
            message_id,
            prompt,
            attempt["cursor"],
            wait=wait and attempt["phase"] == "pressing",
            turn_id=attempt["expected_turn_id"],
            staging=attempt["phase"] == "staging",
        )

    def reconcile(self, wid, sid, prompt, *, message_id):
        """Record fresh SQLite evidence without accessing the Conductor UI."""
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        with self._locked():
            attempt = self._matching_attempt(wid, sid, message_id, digest)
            if attempt is None:
                return None
            return self._attempt_receipt(attempt, prompt)

    def _open_composer(self, stack, ax, target, attempt):
        try:
            ax.open(*target)
        except AccessibilityChatSelection:
            if attempt is None or self.reselect is None:
                raise
            message_id = attempt["message_id"]
            if attempt["reselection"] != "available":
                self._set_reselection(message_id, "manual")
                raise
            # Commit the one navigation before opening a URL, even if the app
            # crashes or the human switches chats again while it loads.
            self._set_reselection(message_id, "attempted")
            try:
                stack.enter_context(self.reselect(*target[1:], message_id))
                ax.open(*target)
            except AccessibilityChatSelection:
                self._set_reselection(message_id, "manual")
                raise
            return True
        if attempt is not None and attempt["reselection"] == "manual":
            self._set_reselection(attempt["message_id"], "attempted")
        return False

    def send(self, wid, sid, prompt, *, message_id, steer_turn=None):
        if not message_id or not prompt.strip():
            raise ValueError("Accessibility delivery requires a message ID and nonempty prompt")
        if prompt != prompt.strip():
            raise AccessibilityRejected("Conductor strips outer whitespace from composer messages")
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        with self._locked(), ExitStack() as stack:
            attempt = self._matching_attempt(wid, sid, message_id, digest)
            turn_id = steer_turn
            if attempt is not None:
                cursor = attempt["cursor"]
                turn_id = attempt["expected_turn_id"]
                receipt = self._attempt_receipt(attempt, prompt, wait=True)
                if receipt:
                    return receipt
            else:
                with closing(self._connect()) as conn:
                    unresolved = conn.execute(
                        "SELECT 1 FROM attempts WHERE session_id=? AND native_message_id IS NULL "
                        "AND phase IN ('staging','pressing')",
                        (sid,),
                    ).fetchone()
                if unresolved:
                    raise AccessibilityUnconfirmed("Resolve the previous Accessibility send first")
            target = self._target(wid, sid, turn_id=turn_id)
            ax = self.ax or _Composer()
            if self._open_composer(stack, ax, target, attempt):
                receipt = self._attempt_receipt(attempt, prompt)
                if receipt:
                    return receipt
                self._target(wid, sid, turn_id=turn_id)

            def confirm():
                return ax.view(*target, busy=True) if turn_id else ax.view(*target)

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
                self._track(wid, sid, message_id, digest, cursor, turn_id)
            if not draft:
                receipt = self._reconcile(
                    sid, message_id, prompt, cursor, wait=False, turn_id=turn_id
                )
                if receipt:
                    return receipt
                try:
                    pasted = ax.enter(editor, prompt, confirm)
                except AccessibilityPasteRejected:
                    self._set_phase(message_id, "paste_rejected")
                    raise
                if pasted is not None:
                    # Only this uninterrupted attempt owns a lossy AX projection.
                    staged_values = (pasted,)
            deadline = time.monotonic() + 3
            while True:
                self._target(wid, sid, turn_id=turn_id)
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
            receipt = self._reconcile(sid, message_id, prompt, cursor, wait=False, turn_id=turn_id)
            if receipt:
                return receipt
            self._set_phase(message_id, "pressing")
            try:
                self._target(wid, sid, turn_id=turn_id)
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
            return self._reconcile(sid, message_id, prompt, cursor, turn_id=turn_id)
