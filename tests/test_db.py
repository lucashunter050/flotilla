import json
import sqlite3
from contextlib import closing

import pytest

from slack_conductor.conductor.db import ConductorDB, classify
from slack_conductor.conductor.transcript import EVENT_OFFSET
from slack_conductor.poller import Poller
from tests.support import message, status


@pytest.mark.parametrize(
    ("agent", "is_error", "expected"),
    [
        ("acp", False, "Actual Alpha answer."),
        ("claude", False, "end_turn"),
        ("acp", True, "end_turn"),
    ],
)
def test_acp_completion_marker_preserves_answer_through_slack_delivery(
    bridge_state, agent, is_error, expected
):
    store, conn, db, slack = bridge_state
    conn.execute("ALTER TABLE sessions ADD COLUMN agent_type TEXT")
    conn.execute("UPDATE sessions SET agent_type=?", (agent,))
    request = status(store, "alpha", "hello")
    message(conn, "user", "hello", "turn")
    message(
        conn,
        "assistant",
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "Actual Alpha answer."}]},
            }
        ),
        "turn",
    )
    message(
        conn,
        "assistant",
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "result": "end_turn",
                "is_error": is_error,
            }
        ),
        "turn",
    )
    Poller(store, db, slack, settle_seconds=0).tick()
    assert store.status(request)["state"] == "complete"
    assert store.status(request)["result"] == expected
    assert expected in slack.edits[-1][1]
    # Observation normalization never rewrites Conductor's persisted transcript.
    assert (
        json.loads(
            conn.execute(
                "SELECT content FROM session_messages ORDER BY rowid DESC LIMIT 1"
            ).fetchone()[0]
        )["result"]
        == "end_turn"
    )


def test_classification_ignores_user_and_nested_agent_output():
    result = json.dumps({"type": "result", "result": "done"})
    assert classify({"role": "user", "content": result}) == []
    assert classify({"role": "assistant", "content": "plain text"}) == []
    assert classify({"role": "assistant", "content": result}) == [("result", "done")]
    assert (
        classify(
            {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "type": "result",
                        "result": "nested",
                        "parent_tool_use_id": "nested-agent",
                    }
                ),
            }
        )
        == []
    )


def test_all_content_blocks_are_classified():
    row = {
        "role": "assistant",
        "content": json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "thinking"},
                        {"type": "tool_use", "name": "Bash", "input": {"command": "pwd"}},
                    ],
                },
            }
        ),
    }
    assert classify(row) == [("status", "thinking"), ("tool", "Bash")]


def test_read_only_and_timestamp_collisions(tmp_path):
    path = tmp_path / "conductor.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE session_messages(session_id, content, created_at)")
        conn.executemany(
            "INSERT INTO session_messages VALUES ('s',?,'same-time')", [("a",), ("b",)]
        )
    db = ConductorDB(path)
    assert [r["content"] for r in db.messages("s", 1)] == ["b"]
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        db.query("DELETE FROM session_messages")


def create_events(conn):
    conn.execute(
        "CREATE TABLE session_events "
        "(session_id, session_index, event_id, event_type, content, received_at, reverted_at)"
    )


def test_event_log_resumes_after_legacy_cursor_without_replaying_migrated_rows(bridge_state):
    _, conn, db, _ = bridge_state
    message(conn, "user", "old input", "old-turn")
    message(conn, "assistant", '{"type":"result","result":"old answer"}', "old-turn")
    old_cursor = db.cursor("s")
    old_id = db.pickup("s", "old input")["id"]
    create_events(conn)
    conn.executemany(
        "INSERT INTO session_events VALUES ('s',?,?,?,?,'same-time',?)",
        [
            (0, "p0", "userMessage", json.dumps({"id": old_id, "message": "old input"}), None),
            (
                1,
                "a1",
                "agent",
                json.dumps(
                    {
                        "turnId": "old-turn",
                        "rawPayload": {
                            "type": "result",
                            "result": "old answer",
                            "uuid": "old-result",
                        },
                    }
                ),
                None,
            ),
            (2, "c2", "checkpointCreated", "{}", None),
            (
                3,
                "p3",
                "userMessage",
                json.dumps(
                    {
                        "id": "native-id",
                        "message": "same time",
                        "state": "sent",
                        "turnId": "new-turn",
                    }
                ),
                None,
            ),
            (4, "a4", "agent", "malformed", None),
            (5, "a5", "agent", '{"rawPayload":{"type":"result","result":"reverted"}}', "later"),
            (
                6,
                "a6",
                "agent",
                '{"turnId":"new-turn","rawPayload":{"type":"result","result":"new answer"}}',
                None,
            ),
        ],
    )
    conn.commit()
    assert [row["seq"] for row in db.messages("s", 0)] == [1, 2, EVENT_OFFSET + 3, EVENT_OFFSET + 6]
    user, result = db.messages("s", old_cursor)
    assert user["id"] == "native-id"
    assert result["turn_id"] == "new-turn"
    assert classify(result) == [("result", "new answer")]
    assert db.messages("s", old_cursor, limit=1) == [user]
    assert db.cursor("s") == EVENT_OFFSET + 6
    assert db.latest_turn("s") == "new-turn"
    assert db.pickup("s", "same time")["seq"] == EVENT_OFFSET + 3
    assert db.pickup_message("s", "native-id")["turn_id"] == "new-turn"
    assert db.has_later_turn("s", old_cursor, "old-turn")
    assert not db.has_later_turn("s", old_cursor, "new-turn")


def test_event_only_session_with_zero_based_index(tmp_path):
    path = tmp_path / "events.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        create_events(conn)
        conn.execute(
            "INSERT INTO session_events VALUES ('s',0,'e0','userMessage',?,'now',NULL)",
            ('{"id":"m0","message":"hello","state":"sent","turnId":"t0"}',),
        )
    db = ConductorDB(path)
    assert db.cursor("s") == EVENT_OFFSET
    assert db.messages("s", EVENT_OFFSET) == []
    assert db.has_user_messages("s")
    assert db.pickup_message("s", "m0")["seq"] == EVENT_OFFSET


def test_queued_event_becomes_one_accepted_input_after_send(bridge_state):
    _, conn, db, _ = bridge_state
    create_events(conn)
    payload = {"id": "native-id", "message": "hello", "turnId": "turn"}
    with conn:
        conn.execute(
            "INSERT INTO session_events VALUES ('s',0,'queued','userMessage',?,'now',NULL)",
            (json.dumps({**payload, "state": "queued"}),),
        )
    cursor = db.cursor("s")
    assert db.pending("s", "hello")
    assert db.pickup_message("s", "native-id") is None
    assert db.messages("s", 0) == []

    with conn:
        conn.execute(
            "INSERT INTO session_events VALUES ('s',1,'sent','userMessage',?,'later',NULL)",
            (json.dumps({**payload, "state": "sent"}),),
        )
    assert not db.pending("s", "hello")
    sent = db.pickup_message("s", "native-id")
    assert sent["seq"] == EVENT_OFFSET + 1
    [row] = db.messages("s", cursor)
    assert row["event"]["kind"] == "input"
    assert row["seq"] == sent["seq"]
