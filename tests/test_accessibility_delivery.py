import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace

import pytest

from slack_conductor.conductor.accessibility import (
    AccessibilityDelivery,
    AccessibilityRejected,
    AccessibilitySteerExpired,
    AccessibilityUnconfirmed,
    _Composer,
    _exact_target,
)


@pytest.fixture
def config(tmp_path):
    root = tmp_path / "workspaces"
    config = SimpleNamespace(
        state_dir=tmp_path / "state",
        conductor_db=tmp_path / "conductor.sqlite",
        repo=tmp_path / "repository",
        workspace_root=root,
    )
    with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
        conn.executescript("""
            CREATE TABLE repos (id TEXT, root_path TEXT);
            CREATE TABLE workspaces (
                local_id TEXT, repository_id TEXT, workspace_path TEXT, state TEXT
            );
            CREATE TABLE sessions (id TEXT, workspace_id TEXT, status TEXT);
            CREATE TABLE session_messages (
                id TEXT, session_id TEXT, role TEXT, content TEXT,
                sent_at TEXT, turn_id TEXT, cancelled_at TEXT
            );
        """)
        conn.execute("INSERT INTO repos VALUES ('repo', ?)", (str(config.repo),))
        conn.execute(
            "INSERT INTO workspaces VALUES ('wid', 'repo', ?, 'ready')",
            (str(root / "workspace"),),
        )
        conn.execute("INSERT INTO sessions VALUES ('sid', 'wid', 'idle')")
    return config


def add_message(config, native_id="native", sid="sid", prompt="hello", turn_id="turn"):
    with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
        conn.execute(
            "INSERT INTO session_messages VALUES (?, ?, 'user', ?, 'now', ?, NULL)",
            (native_id, sid, prompt, turn_id),
        )


class Composer:
    def __init__(self, config):
        self.config = config
        self.target = ("repo", "wid", "sid")
        self.draft = ""
        self.presses = 0
        self.edits = 0
        self.record = True
        self.action_error = False
        self.views = 0
        self.move_at = None
        self.on_enter = lambda: None
        self.turn_id = "turn"

    def open(self, *target):
        assert target == ("repo", "wid", "sid")

    def view(self, *target, busy=False):
        self.views += 1
        if self.views == self.move_at or target != self.target:
            raise AccessibilityRejected("focus or tab switched")
        return "editor", ("send" if self.draft or not busy else None), self.draft

    def enter(self, editor, prompt, confirm):
        current, _, draft = confirm()
        assert current == editor and draft == ""
        self.edits += 1
        self.draft = prompt
        self.on_enter()

    def enabled(self, button):
        return button == "send" and bool(self.draft)

    def press(self, button):
        assert button == "send"
        self.presses += 1
        if self.record:
            add_message(self.config, turn_id=self.turn_id)
        if self.action_error:
            raise RuntimeError("AX timed out after performing the action")


def test_success_reconciles_exact_fresh_user_message_once(config):
    add_message(config, native_id="historical")
    add_message(config, native_id="foreign", sid="other")
    ax = Composer(config)
    ax.action_error = True
    adapter = AccessibilityDelivery(config, ax, receipt_timeout=0)
    result = adapter.send("wid", "sid", "hello", message_id="logical")
    assert result == {"message_id": "logical", "native_message_id": "native", "turn_id": "turn"}
    restarted = AccessibilityDelivery(config, ax, receipt_timeout=0)
    assert restarted.send("wid", "sid", "hello", message_id="logical") == result
    assert restarted.receipt("other", "logical") is None
    with pytest.raises(ValueError, match="reused"):
        restarted.send("wid", "sid", "different", message_id="logical")
    assert ax.presses == 1


def test_unconfirmed_press_never_repeats_and_late_pickup_reconciles(config):
    add_message(config, native_id="historical")
    ax = Composer(config)
    ax.record = False
    with pytest.raises(AccessibilityUnconfirmed):
        AccessibilityDelivery(config, ax, receipt_timeout=0).send(
            "wid", "sid", "hello", message_id="logical"
        )

    restarted = AccessibilityDelivery(config, ax, receipt_timeout=0)
    with pytest.raises(AccessibilityUnconfirmed):
        restarted.send("wid", "sid", "hello", message_id="logical")
    with pytest.raises(AccessibilityUnconfirmed, match="previous"):
        restarted.send("wid", "sid", "hello", message_id="new")
    add_message(config)
    assert restarted.send("wid", "sid", "hello", message_id="logical")["native_message_id"] == (
        "native"
    )
    assert ax.presses == 1


def test_competing_callers_share_same_durable_attempt(config):
    ax = Composer(config)
    adapters = [AccessibilityDelivery(config, ax, receipt_timeout=0) for _ in range(2)]
    start = threading.Barrier(2)
    results = []

    def send(adapter):
        start.wait()
        results.append(adapter.send("wid", "sid", "hello", message_id="logical"))

    threads = [threading.Thread(target=send, args=(adapter,)) for adapter in adapters]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 2 and results[0] == results[1]
    assert ax.presses == 1


def test_existing_draft_is_preserved(config):
    ax = Composer(config)
    ax.draft = "unfinished"
    with pytest.raises(AccessibilityRejected, match="unsent draft"):
        AccessibilityDelivery(config, ax).send("wid", "sid", "hello", message_id="logical")
    assert ax.presses == ax.edits == 0
    assert ax.draft == "unfinished"


@pytest.mark.parametrize(("when", "edits"), [(1, 0), (2, 0), (3, 1), (4, 1)])
def test_focus_or_tab_changes_stop_send(config, when, edits):
    ax = Composer(config)
    ax.move_at = when
    adapter = AccessibilityDelivery(config, ax)
    with pytest.raises(AccessibilityRejected, match="switched"):
        adapter.send("wid", "sid", "hello", message_id="logical")
    assert ax.presses == 0 and ax.edits == edits
    assert adapter.receipt("sid", "logical") is None


def test_target_url_checks_entire_path_and_unique_session_parameter():
    base = "tauri://localhost/project/repo/workspace/wid?activeTabType=session&sessionId="
    assert _exact_target(base + "sid&extra=1", "repo", "wid", "sid")
    assert not _exact_target(base + "sid&sessionId=other", "repo", "wid", "sid")
    assert not _exact_target(base + "sid2", "repo", "wid", "sid")
    assert not _exact_target(base.replace("/wid?", "/wid2?") + "sid", "repo", "wid", "sid")


def test_project_membership_uses_distinct_project_identity(config):
    with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
        conn.executescript("""
            ALTER TABLE workspaces ADD COLUMN project_id TEXT;
            ALTER TABLE workspaces DROP COLUMN repository_id;
            UPDATE workspaces SET project_id='project';
            CREATE TABLE project_repositories (project_id TEXT, repository_id TEXT);
            INSERT INTO project_repositories VALUES ('project', 'repo');
        """)
    adapter = AccessibilityDelivery(config, Composer(config))
    assert adapter._target("wid", "sid") == ("project", "wid", "sid")
    with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
        conn.execute("INSERT INTO project_repositories VALUES ('project', 'other-repo')")
    with pytest.raises(AccessibilityRejected, match="configured repository"):
        adapter.send("wid", "sid", "hello", message_id="logical")


def test_staged_attachment_or_pending_outbox_refuses_editor_access(config):
    with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
        conn.executescript("""
            CREATE TABLE attachments (session_id TEXT, is_draft INTEGER);
            INSERT INTO attachments VALUES ('sid', 1);
            CREATE TABLE session_messages_outbox (session_id TEXT, state TEXT);
            INSERT INTO session_messages_outbox VALUES ('sid', 'waiting');
        """)
    ax = Composer(config)
    adapter = AccessibilityDelivery(config, ax)
    with pytest.raises(AccessibilityRejected, match="staged attachments"):
        adapter.send("wid", "sid", "hello", message_id="logical")
    with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
        conn.execute("DELETE FROM attachments")
    with pytest.raises(AccessibilityRejected, match="queued work"):
        adapter.send("wid", "sid", "hello", message_id="logical")
    assert ax.edits == ax.presses == 0


@pytest.mark.parametrize(
    ("enabled", "child_label", "expected"),
    [
        (False, "What do you want to work on?", ""),
        (True, "What do you want to work on?", None),
        (False, "Different text", None),
    ],
)
def test_native_placeholder_requires_matching_child_and_disabled_send(
    config, enabled, child_label, expected
):
    placeholder = "What do you want to work on?"
    elements = {
        "composer": {"AXRole": "AXGroup", "AXDescription": "composer"},
        "editor": {
            "AXRole": "AXTextArea",
            "AXTitle": placeholder,
            "AXDescription": placeholder,
            "AXValue": placeholder + "\n",
            "AXChildren": ["outer"],
        },
        "outer": {"AXRole": "AXGroup", "AXChildren": ["inner"]},
        "inner": {"AXRole": "AXGroup", "AXChildren": ["placeholder"]},
        "placeholder": {"AXRole": "AXStaticText", "AXValue": child_label},
        "send": {"AXRole": "AXButton", "AXTitle": "Send message ↵", "AXEnabled": enabled},
    }
    composer = _Composer.__new__(_Composer)
    composer._area = lambda *target: "area"
    composer.attr = lambda name, key: elements.get(name, {}).get(key)
    composer.walk = lambda root: elements if root == "area" else ("editor", "send")
    assert composer.view("repo", "wid", "sid")[2] == (
        placeholder + "\n" if expected is None else expected
    )
    if expected is None:
        composer.open = lambda *target: None
        with pytest.raises(AccessibilityRejected, match="unsent draft"):
            AccessibilityDelivery(config, composer).send(
                "wid", "sid", "hello", message_id="logical"
            )


@pytest.mark.parametrize("move_at", [2, 3, 4])
def test_retry_recovers_staging_without_repeating_edit(config, move_at):
    ax = Composer(config)
    ax.move_at = move_at
    with pytest.raises(AccessibilityRejected, match="switched"):
        AccessibilityDelivery(config, ax, receipt_timeout=0).send(
            "wid", "sid", "hello", message_id="logical"
        )
    assert ax.presses == 0
    assert ax.draft == ("" if move_at == 2 else "hello")
    attempts_after_recovery = ax.edits + (not ax.draft)
    result = AccessibilityDelivery(config, ax, receipt_timeout=0).send(
        "wid", "sid", "hello", message_id="logical"
    )
    assert result["native_message_id"] == "native"
    assert ax.edits == attempts_after_recovery
    assert ax.presses == 1


def test_staging_retry_preserves_replacement_human_draft(config):
    ax = Composer(config)
    ax.move_at = 3
    with pytest.raises(AccessibilityRejected, match="switched"):
        AccessibilityDelivery(config, ax).send("wid", "sid", "hello", message_id="logical")
    ax.draft = "human replacement"
    with pytest.raises(AccessibilityRejected, match="unsent draft"):
        AccessibilityDelivery(config, ax).send("wid", "sid", "hello", message_id="logical")
    assert ax.draft == "human replacement"
    assert ax.edits == 1 and ax.presses == 0


def test_staging_retry_reconciles_manual_send_before_accessing_ui(config):
    ax = Composer(config)
    ax.move_at = 3
    with pytest.raises(AccessibilityRejected, match="switched"):
        AccessibilityDelivery(config, ax).send("wid", "sid", "hello", message_id="logical")
    ax.target = ("repo", "wid", "other")
    adapter = AccessibilityDelivery(config, ax)
    assert adapter.attempt_phase("other", "logical") is None
    assert adapter.attempt_phase("sid", "logical") == "staging"
    assert adapter.reconcile("wid", "sid", "hello", message_id="logical") is None
    add_message(config)
    receipt = adapter.reconcile("wid", "sid", "hello", message_id="logical")
    assert receipt["native_message_id"] == "native"
    assert adapter.attempt_phase("sid", "logical") == "settled"
    assert adapter.send("wid", "sid", "hello", message_id="logical") == receipt
    assert ax.edits == 1 and ax.presses == 0


def test_staging_retry_does_not_resend_manual_send_in_outbox(config):
    ax = Composer(config)
    ax.move_at = 3
    with pytest.raises(AccessibilityRejected, match="switched"):
        AccessibilityDelivery(config, ax).send("wid", "sid", "hello", message_id="logical")
    ax.draft = ""
    with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
        conn.execute(
            "CREATE TABLE session_messages_outbox (session_id TEXT, state TEXT, delivery_payload TEXT)"
        )
        conn.execute(
            "INSERT INTO session_messages_outbox VALUES ('sid', 'ready', ?)",
            ('{"message":"hello"}',),
        )
    with pytest.raises(AccessibilityUnconfirmed, match="still processing"):
        AccessibilityDelivery(config, ax).send("wid", "sid", "hello", message_id="logical")
    assert ax.edits == 1 and ax.presses == 0


def test_crash_after_press_fence_leaves_attempt_unconfirmed(config):
    ax = Composer(config)
    view = ax.view

    def crash_before_press(*target):
        if ax.views == 3:
            raise KeyboardInterrupt()
        return view(*target)

    ax.view = crash_before_press
    with pytest.raises(KeyboardInterrupt):
        AccessibilityDelivery(config, ax, receipt_timeout=0).send(
            "wid", "sid", "hello", message_id="logical"
        )
    ax.view = view
    assert ax.draft == "hello"
    assert AccessibilityDelivery(config, ax).attempt_phase("sid", "logical") == "pressing"
    with pytest.raises(AccessibilityUnconfirmed):
        AccessibilityDelivery(config, ax, receipt_timeout=0).send(
            "wid", "sid", "hello", message_id="logical"
        )
    assert ax.edits == 1 and ax.presses == 0


def test_busy_composer_can_stage_when_only_stop_exists():
    label = "Add a follow up"
    elements = {
        "composer": {"AXRole": "AXGroup", "AXDescription": "composer"},
        "editor": {
            "AXRole": "AXTextArea",
            "AXTitle": label,
            "AXDescription": label,
            "AXValue": label + "\n",
            "AXChildren": ["placeholder"],
        },
        "placeholder": {"AXRole": "AXStaticText", "AXValue": label},
        "stop": {"AXRole": "AXButton", "AXEnabled": True},
    }
    composer = _Composer.__new__(_Composer)
    composer._area = lambda *target: "area"
    composer.attr = lambda name, key: elements[name].get(key)
    composer.walk = lambda root: elements if root == "area" else tuple(elements)[1:]
    assert composer.view("repo", "wid", "sid", busy=True) == ("editor", None, "")
    elements["editor"]["AXValue"] = "staged"
    elements["send"] = {"AXRole": "AXButton", "AXTitle": "Send message ↵", "AXEnabled": True}
    assert composer.view("repo", "wid", "sid", busy=True) == ("editor", "send", "staged")


def start_turn(config):
    add_message(config, "initial", prompt="running", turn_id="active")
    with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
        conn.execute("UPDATE sessions SET status='working' WHERE id='sid'")


def test_steer_uses_active_turn_and_replays_receipt(config):
    start_turn(config)
    ax = Composer(config)
    ax.turn_id = "active"
    delivery = AccessibilityDelivery(config, ax, receipt_timeout=0)
    args = {"message_id": "steer", "steer_turn": "active"}
    receipt = delivery.send("wid", "sid", "hello", **args)
    assert receipt["turn_id"] == "active"
    assert delivery.send("wid", "sid", "hello", **args) == receipt
    assert ax.presses == 1


@pytest.mark.parametrize("manual_before_reconcile", [False, True])
def test_staged_steer_expires_without_touching_draft_or_blocking_new_message(
    config, manual_before_reconcile
):
    start_turn(config)
    ax = Composer(config)
    ax.move_at = 3
    delivery = AccessibilityDelivery(config, ax, receipt_timeout=0)
    with pytest.raises(AccessibilityRejected, match="switched"):
        delivery.send("wid", "sid", "hello", message_id="steer", steer_turn="active")
    with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
        conn.execute("UPDATE sessions SET status='idle' WHERE id='sid'")
    # An idle flag can appear after a reload. It is insufficient by itself.
    assert delivery.reconcile("wid", "sid", "hello", message_id="steer") is None
    if manual_before_reconcile:
        add_message(config, "manual", prompt="hello", turn_id="replacement")
    else:
        with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
            conn.execute(
                "INSERT INTO session_messages VALUES "
                "('result', 'sid', 'assistant', ?, 'now', 'active', NULL)",
                ('{"type":"result"}',),
            )
    with pytest.raises(AccessibilitySteerExpired, match="Review the draft"):
        delivery.reconcile("wid", "sid", "hello", message_id="steer")
    assert delivery.attempt_phase("sid", "steer") == "abandoned"
    assert ax.draft == "hello" and ax.edits == 1 and ax.presses == 0

    if not manual_before_reconcile:
        add_message(config, "manual", prompt="hello", turn_id="replacement")
    restarted = AccessibilityDelivery(config, ax, receipt_timeout=0)
    with pytest.raises(AccessibilitySteerExpired, match="Review the draft"):
        restarted.send("wid", "sid", "hello", message_id="steer")
    assert restarted.receipt("sid", "steer") is None
    with pytest.raises(AccessibilityRejected, match="unsent draft"):
        restarted.send("wid", "sid", "hello", message_id="new")
    ax.draft = ""
    assert restarted.send("wid", "sid", "hello", message_id="new")["native_message_id"] == (
        "native"
    )
    assert ax.edits == 2 and ax.presses == 1


def test_steer_receipt_on_other_turn_stays_unconfirmed(config):
    start_turn(config)
    ax = Composer(config)
    ax.turn_id = "other"
    delivery = AccessibilityDelivery(config, ax, receipt_timeout=0)
    for _ in range(2):
        with pytest.raises(AccessibilityUnconfirmed, match="different turn"):
            delivery.send("wid", "sid", "hello", message_id="steer", steer_turn="active")
    assert delivery.receipt("sid", "steer") is None
    assert ax.presses == 1


def test_staged_steer_reconciles_same_turn_manual_send_before_expiry(config):
    start_turn(config)
    ax = Composer(config)
    ax.move_at = 3
    delivery = AccessibilityDelivery(config, ax, receipt_timeout=0)
    with pytest.raises(AccessibilityRejected, match="switched"):
        delivery.send("wid", "sid", "hello", message_id="steer", steer_turn="active")
    add_message(config, "manual", prompt="hello", turn_id="active")
    with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
        conn.execute("UPDATE sessions SET status='idle' WHERE id='sid'")
    assert delivery.reconcile("wid", "sid", "hello", message_id="steer")["native_message_id"] == (
        "manual"
    )
    assert ax.presses == 0


def test_pressed_steer_never_releases_ownership_after_turn_changes(config):
    start_turn(config)
    ax = Composer(config)
    ax.record = False
    delivery = AccessibilityDelivery(config, ax, receipt_timeout=0)
    with pytest.raises(AccessibilityUnconfirmed):
        delivery.send("wid", "sid", "hello", message_id="steer", steer_turn="active")
    add_message(config, "manual", prompt="hello", turn_id="replacement")
    with pytest.raises(AccessibilityUnconfirmed, match="different turn"):
        delivery.reconcile("wid", "sid", "hello", message_id="steer")
    assert delivery.attempt_phase("sid", "steer") == "pressing"
    with pytest.raises(AccessibilityUnconfirmed, match="previous"):
        delivery.send("wid", "sid", "hello", message_id="new")
    assert ax.presses == 1
