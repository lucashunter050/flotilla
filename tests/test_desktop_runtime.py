import sqlite3
import sys
from contextlib import closing, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from slack_conductor.conductor.accessibility import AccessibilityChatSelection, _Composer
from slack_conductor.conductor.desktop import Desktop, DesktopDB, DesktopRuntime
from slack_conductor.conductor.journal import Unconfirmed
from slack_conductor.conductor.ui_observation import DesktopActivity
from slack_conductor.config import Config
from slack_conductor.runtime import CONDUCTOR_CHAT_SELECTION, Unsupported


@pytest.mark.parametrize("staged", [False, True])
def test_selected_chat_restores_previous_tab_only_when_draft_is_released(monkeypatch, staged):
    from slack_conductor.conductor import desktop

    previous, target = ("old-workspace", "old-chat"), ("workspace", "chat")
    visible = previous
    app = Mock(pid=12)
    app.unattended.return_value = False
    app.focused_pid.return_value = 34
    app.wait.side_effect = lambda predicate, *args, **kwargs: predicate()
    monkeypatch.setitem(
        sys.modules, "slack_conductor.conductor.inspector", SimpleNamespace(Inspector=lambda: app)
    )
    monkeypatch.setattr(desktop, "_visible_chat", lambda *args, **kwargs: visible)

    def open_chat(command, **kwargs):
        nonlocal visible
        visible = target if command[-1] == desktop.reveal_url(*target) else previous

    monkeypatch.setattr(desktop.subprocess, "run", open_chat)
    with pytest.raises(Unconfirmed), desktop.selected_chat(*target, staging=lambda: staged):
        assert visible == target
        raise Unconfirmed("Interrupted")
    assert visible == (target if staged else previous)
    app.activate.assert_called_once_with(34, only_if=12)


def test_background_composer_requires_exact_chat_and_unlocked_desktop():
    composer = _Composer.__new__(_Composer)
    composer.app = Mock()
    composer.app.unattended.return_value = False
    composer.app.find.return_value = "area"
    composer.attr = lambda node, key: {
        (composer.app.app, "AXFocusedWindow"): "window",
        (
            "area",
            "AXURL",
        ): "tauri://localhost/project/p/workspace/w?activeTabType=session&sessionId=s",
    }.get((node, key))
    assert composer._area("p", "w", "s") == "area"
    assert composer._area("p", "w", "different") is None
    with pytest.raises(AccessibilityChatSelection):
        composer._area("p", "w", "different", detect_other_chat=True)
    composer.app.focused_pid.assert_not_called()
    composer.app.unattended.return_value = True
    assert composer._area("p", "w", "different", detect_other_chat=True) is None


def test_sidebar_requires_matching_live_rest_and_durable_session_state():
    cached = Mock(return_value={"w": {"Unread"}})
    generation = Mock(return_value="app:first")
    now = Mock(return_value=1)
    activity = DesktopActivity(read=cached, process=generation, clock=now)
    row = {"workspace_id": "w", "status": "idle"}
    assert activity.snapshot(row)["runtime"]["activity"] == "idle"
    assert activity.snapshot({**row, "workspace_id": "other"})["status"] == "reconnecting"
    cached.assert_called_once()
    now.return_value = 4
    cached.return_value = {"w": {"Working", "Unread"}}
    assert activity.snapshot(row)["status"] == "working"
    cached.return_value = {"w": {"Waiting for background tasks", "Unread"}}
    generation.return_value = "app:replacement"
    assert activity.snapshot(row)["status"] == "waiting"
    generation.return_value = None
    assert activity.snapshot(row)["status"] == "reconnecting"


def test_session_inventory_only_reads_live_activity_for_open_workspaces(tmp_path):
    config = Config(state_dir=tmp_path, conductor_db=tmp_path / "conductor.db")
    with closing(sqlite3.connect(config.conductor_db)) as db, db:
        db.executescript("""
            CREATE TABLE workspaces (local_id TEXT, state TEXT);
            CREATE TABLE sessions (id TEXT, workspace_id TEXT, status TEXT);
            INSERT INTO workspaces VALUES ('w1', 'archived'), ('w2', 'ready');
            INSERT INTO sessions VALUES ('s1', 'w1', 'idle'), ('s2', 'w2', 'idle');
        """)
    activity = Mock()
    activity.snapshot.side_effect = lambda row, **kwargs: row | {"status": "working"}
    native = SimpleNamespace(db=DesktopDB(config.conductor_db, None, activity))
    runtime = DesktopRuntime(config, native)
    runtime.bind({"s1": "w1", "s2": "w2"})

    inventory = {item["session_id"]: item for item in runtime.sessions()}

    assert (inventory["s1"]["state"], inventory["s1"]["activity"]) == ("archived", "idle")
    assert (inventory["s2"]["state"], inventory["s2"]["activity"]) == ("ready", "working")
    assert activity.snapshot.call_count == 1
    assert activity.snapshot.call_args.args[0]["id"] == "s2"


def test_busy_queue_retries_without_touching_the_composer(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path)
    native = Desktop(cfg)
    native.validate = Mock()
    native.delivery = Mock()
    native.delivery.reconcile.return_value = None
    native.delivery.attempt_phase.return_value = None
    native.db.pickup_message = Mock(return_value=None)
    monkeypatch.setattr(
        "slack_conductor.conductor.db.ConductorDB.session", lambda self, sid: {"status": "working"}
    )
    with pytest.raises(Unconfirmed):
        native.send("w", "s", "p", {"send_mode": "queue"}, message_id="m")
    native.delivery.send.assert_not_called()


def test_waiting_steer_resumes_against_exact_active_turn(tmp_path, monkeypatch):
    native = Desktop(Config(state_dir=tmp_path))
    native.validate = Mock()
    native.delivery = Mock()
    native.delivery.reconcile.return_value = None
    native.delivery.attempt_phase.return_value = None
    native.db.pickup_message = Mock(return_value=None)
    native.db.has_user_messages = Mock(return_value=True)
    native.db.latest_turn = Mock(return_value="active-turn")
    native.provision = Mock()
    session = {"status": "waiting", "model": "opus-5-5-1m"}
    monkeypatch.setattr("slack_conductor.conductor.db.ConductorDB.session", lambda *args: session)
    selected = Mock(return_value=nullcontext())
    monkeypatch.setattr("slack_conductor.conductor.desktop.selected_chat", selected)
    options = {"send_mode": "steer", "model": "Opus 5.5"}
    with pytest.raises(Unconfirmed, match="background work"):
        native.send("w", "s", "p", options, message_id="m")
    selected.assert_not_called()
    native.delivery.send.assert_not_called()
    session["status"] = "working"
    native.send("w", "s", "p", options, message_id="m")
    native.delivery.send.assert_called_once_with(
        "w", "s", "p", message_id="m", steer_turn="active-turn"
    )


def test_uncertain_prior_transport_send_cannot_change_routes(tmp_path):
    cfg = Config(state_dir=tmp_path)
    native = Desktop(cfg)
    native.validate = Mock()
    native.db.pickup_message = Mock(return_value=None)
    native.legacy.enqueue("send:mid", {"op": "send", "message_id": "mid"})
    with pytest.raises(Unconfirmed, match="already owns"):
        native.send("w", "s", "p", {"send_mode": "queue"}, message_id="mid")


def test_existing_message_receipt_maps_to_actual_desktop_message(monkeypatch, tmp_path):
    delivery = Mock()
    delivery.receipt.return_value = {"native_message_id": "real-id"}
    db = DesktopDB(tmp_path / "native", delivery, None)
    monkeypatch.setattr(
        "slack_conductor.conductor.db.ConductorDB.pickup_message", lambda self, sid, mid: (sid, mid)
    )
    assert db.pickup_message("native-chat", "flotilla-id") == ("native-chat", "real-id")


def test_desktop_reports_only_working_capabilities(tmp_path):
    cfg = Config(state_dir=tmp_path, model="Opus 5.5")
    native = Desktop(cfg)
    native.ready = lambda: True
    runtime = DesktopRuntime(cfg, native)
    probe = runtime.probe()
    assert probe["capabilities"]["queue"] and probe["capabilities"]["steer"]
    assert cfg.model in probe["configuration"]["models"]
    assert not probe["capabilities"]["respond"]
    assert probe["capabilities"]["close_session"]


def test_receipt_exposes_desktop_wait_reason_without_accessing_live_ui(tmp_path):
    cfg = Config(state_dir=tmp_path)
    db = Mock()
    db.pickup.return_value = None
    db.pending.return_value = False
    delivery = Mock()
    delivery.wait_reason.return_value = CONDUCTOR_CHAT_SELECTION
    runtime = DesktopRuntime(cfg, SimpleNamespace(db=db, delivery=delivery))
    runtime.bind({"sid": "wid"})

    receipt = runtime.observe("sid", prompt="hello", view="receipt")["receipt"]
    assert receipt["state"] == "received"
    assert receipt["wait_reason"] == CONDUCTOR_CHAT_SELECTION
    delivery.wait_reason.assert_called_once_with("wid", "sid", "hello")

    db.pickup.return_value = {"seq": 5, "turn_id": "turn"}
    receipt = runtime.observe("sid", prompt="hello", view="receipt")["receipt"]
    assert receipt["state"] == "picked_up"
    assert "wait_reason" not in receipt
    delivery.wait_reason.assert_called_once()


def test_abandoned_steer_is_terminal_before_any_focus_or_composer_action(tmp_path):
    from slack_conductor.conductor.accessibility import AccessibilitySteerExpired

    native = Desktop(Config(state_dir=tmp_path))
    native.validate = Mock()
    native.delivery = Mock()
    native.delivery.reconcile.side_effect = AccessibilitySteerExpired()
    with pytest.raises(Unsupported, match="Review the draft"):
        native.send("w", "s", "p", {"send_mode": "steer"}, message_id="m")
    native.delivery.send.assert_not_called()


@pytest.mark.parametrize(
    ("status", "expected", "message"),
    [
        ("waiting", Unconfirmed, "background work"),
        ("needs_user_input", Unsupported, "Respond to the pending request"),
        ("needs_user_permission", Unsupported, "Respond to the pending request"),
        ("needs_plan_response", Unsupported, "Respond to the pending request"),
    ],
)
def test_queue_and_approvals_are_classified_before_composer(
    tmp_path, monkeypatch, status, expected, message
):
    native = Desktop(Config(state_dir=tmp_path))
    native.validate = Mock()
    native.delivery = Mock()
    native.delivery.reconcile.return_value = None
    native.delivery.attempt_phase.return_value = None
    native.db.pickup_message = Mock(return_value=None)
    monkeypatch.setattr(
        "slack_conductor.conductor.db.ConductorDB.session", lambda *args: {"status": status}
    )
    with pytest.raises(expected, match=message):
        native.send("w", "s", "p", {"send_mode": "queue"}, message_id="m")
    native.delivery.send.assert_not_called()


@pytest.mark.parametrize("shortcut", [False, True])
def test_archive_uses_bound_row_and_its_normal_menu_item(monkeypatch, shortcut):
    from slack_conductor.conductor import desktop_archive

    app = Mock()
    app.unattended.return_value = False
    app.window.return_value = "window"
    app.find.side_effect = [None, "menu", *([None] if shortcut else []), "archive"]
    app.wait.side_effect = lambda predicate, message: predicate()
    urls = {
        "row": "tauri://localhost/project/p/workspace/w",
        "other": "tauri://localhost/project/q/workspace/w",
    }

    def attr(element, key):
        return urls.get(element) if key == "AXURL" else element == "archive" and key == "AXEnabled"

    monkeypatch.setitem(
        sys.modules,
        "slack_conductor.conductor.inspector",
        SimpleNamespace(Inspector=lambda: app, attr=attr),
    )
    monkeypatch.setattr(
        desktop_archive, "workspace_links", lambda window: [("w", "other"), ("w", "row")]
    )
    desktop_archive.press_archive({"project_id": "p", "id": "w"})
    assert [call.args for call in app.press.call_args_list] == [("row", "AXShowMenu"), ("archive",)]
    app.find.assert_called_with(
        "menu", role="AXMenuItem", title="Archive ⌘⇧A" if shortcut else "Archive"
    )

    app.reset_mock()
    app.find.side_effect = ["unrelated-menu"]
    with pytest.raises(Unsupported, match="Dismiss"):
        desktop_archive.press_archive({"project_id": "p", "id": "w"})
    app.press.assert_not_called()
    with pytest.raises(Unsupported, match="sidebar"):
        desktop_archive.press_archive({"project_id": "p", "id": "unbound"})
    app.press.assert_not_called()


@pytest.mark.parametrize("archived", [True, False])
def test_close_waits_for_target_state_and_reconciles_replays(tmp_path, monkeypatch, archived):
    from slack_conductor.conductor import desktop_archive

    native = Desktop(Config(state_dir=tmp_path))
    native.validate = Mock()
    native.db.workspace = Mock(
        side_effect=[
            {"state": state} for state in ["ready", "archived" if archived else "ready", "archived"]
        ]
    )
    press = Mock()
    monkeypatch.setattr(desktop_archive, "press_archive", press)

    def wait(predicate, message, timeout):
        if not predicate():
            raise message

    monkeypatch.setitem(
        sys.modules,
        "slack_conductor.conductor.inspector",
        SimpleNamespace(Inspector=SimpleNamespace(wait=wait)),
    )
    if archived:
        native.archive("w", "s")
    else:
        with pytest.raises(Unsupported, match="unconfirmed"):
            native.archive("w", "s")
    native.archive("w", "s")
    press.assert_called_once()
    native.validate.assert_called_once_with("w", "s")
