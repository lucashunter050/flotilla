import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest

from slack_conductor.conductor.db import ConductorDB
from slack_conductor.conductor.desktop_state import persisted_idle
from slack_conductor.conductor.ui_observation import DesktopActivity

START = "123:" + datetime(2026, 11, 30, 20, tzinfo=UTC).astimezone().strftime(
    "%a %b %d %H:%M:%S %Y"
)
RESTART = "456:" + datetime(2026, 11, 30, 21, tzinfo=UTC).astimezone().strftime(
    "%a %b %d %H:%M:%S %Y"
)
LIVE = {"status": "idle", "backgroundTasks": [], "pendingSteerMessageIds": []}


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "conductor.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""
            CREATE TABLE sessions (
                id TEXT, workspace_id TEXT, status TEXT, closed_at TEXT, queue_paused_at TEXT
            );
            CREATE TABLE workspaces (local_id TEXT, state TEXT, hosting_server_url TEXT);
            CREATE TABLE session_state (session_id TEXT, live_state TEXT, live_state_updated_at TEXT);
            CREATE TABLE session_messages (
                id TEXT, session_id TEXT, role TEXT, turn_id TEXT, content TEXT,
                sent_at TEXT, created_at TEXT, cancelled_at TEXT
            );
            CREATE TABLE session_messages_outbox (session_id TEXT, state TEXT);
            INSERT INTO sessions VALUES ('s','w','idle',NULL,NULL);
            INSERT INTO workspaces VALUES ('w','ready',NULL);
            INSERT INTO session_messages VALUES (
                'user','s','user','turn','message',
                '2026-11-30T20:30:00Z','2026-11-30T20:30:00Z',NULL
            );
            INSERT INTO session_messages VALUES (
                'result','s','assistant','turn','{"type":"result"}',
                '2026-11-30T20:30:01Z','2026-11-30T20:30:01Z',NULL
            );
        """)
        conn.execute(
            "INSERT INTO session_state VALUES ('s',?,'2026-11-30T20:30:02Z')", (json.dumps(LIVE),)
        )
    db = ConductorDB(path)
    return db, db.session("s")


def test_current_result_can_confirm_idle_without_sidebar(source):
    db, session = source
    activity = DesktopActivity(read=dict, process=lambda: START)
    assert activity.snapshot(session, persisted=lambda app: persisted_idle(db, session, app))[
        "runtime"
    ] == {"activity": "idle", "instance_id": START}

    busy = DesktopActivity(read=lambda: {"w": {"Working"}}, process=lambda: START)
    assert (
        busy.snapshot(session, persisted=lambda app: persisted_idle(db, session, app))["status"]
        == "working"
    )


def test_event_result_confirms_idle_until_user_message_is_queued(source):
    db, session = source
    with closing(sqlite3.connect(db.path)) as conn, conn:
        conn.executescript("""
            DROP TABLE session_messages;
            CREATE TABLE session_events (
                session_id TEXT, session_index INTEGER, event_type TEXT, content TEXT,
                event_id TEXT, received_at TEXT, reverted_at TEXT
            );
            INSERT INTO session_events VALUES (
                's', 0, 'userMessage',
                '{"id":"user","message":"message","turnId":"turn","state":"sent"}',
                'input', '2026-11-30T20:30:00Z', NULL
            ), (
                's', 1, 'agent', '{"turnId":"turn","rawPayload":{"type":"result"}}',
                'result', '2026-11-30T20:30:01Z', NULL
            );
        """)
    assert persisted_idle(db, session, START)
    with closing(sqlite3.connect(db.path)) as conn, conn:
        conn.execute("""
            INSERT INTO session_events VALUES (
                's', 2, 'userMessage', '{"id":"pending","message":"queued","state":"queued"}',
                'pending', '2026-11-30T20:30:03Z', NULL
            )
        """)
    assert not persisted_idle(db, session, START)


@pytest.mark.parametrize(
    ("statement", "args"),
    [
        ("DELETE FROM session_state", ()),
        ("UPDATE session_state SET live_state='{}'", ()),
        (
            "UPDATE session_state SET live_state=?",
            (json.dumps({**LIVE, "backgroundTasks": [{"id": "active"}]}),),
        ),
        ("UPDATE session_state SET live_state_updated_at='2026-11-30T20:29:59Z'", ()),
        ("UPDATE session_messages SET turn_id='other' WHERE role='assistant'", ()),
        ("INSERT INTO session_messages_outbox VALUES ('s','ready')", ()),
        ("UPDATE sessions SET status='waiting'", ()),
    ],
)
def test_refuses_uncorrelated_or_incomplete_state(source, statement, args):
    db, session = source
    with closing(sqlite3.connect(db.path)) as conn, conn:
        conn.execute(statement, args)
    assert not persisted_idle(db, session, START)


def test_refuses_previous_process_and_generation_change(source):
    db, session = source
    assert not persisted_idle(db, session, RESTART)
    processes = iter([START, RESTART])
    activity = DesktopActivity(read=dict, process=lambda: next(processes))
    assert (
        activity.snapshot(session, persisted=lambda app: persisted_idle(db, session, app))["status"]
        == "reconnecting"
    )
