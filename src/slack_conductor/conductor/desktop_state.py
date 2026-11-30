"""Conservative read-only evidence of desktop chat completion."""

import json
import sqlite3
from datetime import UTC, datetime

from .events import normalize


def _timestamp(value):
    if not isinstance(value, str):
        raise TypeError("Missing Conductor timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        # SQLite's datetime('now') fallback is UTC.
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def persisted_idle(db, session, incarnation):
    """Use a current-generation idle record only after a matching durable native turn."""
    try:
        _, started = incarnation.split(":", 1)
        started_at = datetime.strptime(started, "%a %b %d %H:%M:%S %Y").astimezone().timestamp()
        rows = db.query(
            """
            WITH latest_input AS (
                SELECT rowid AS cursor, id, turn_id, sent_at
                FROM session_messages
                WHERE session_id=? AND role='user'
                  AND sent_at IS NOT NULL AND cancelled_at IS NULL
                ORDER BY rowid DESC LIMIT 1
            )
            SELECT a.content, a.created_at AS result_at, u.sent_at AS input_at,
                   st.live_state, st.live_state_updated_at
            FROM sessions s
            JOIN workspaces w ON w.local_id=s.workspace_id
            JOIN session_state st ON st.session_id=s.id
            JOIN latest_input u
            JOIN session_messages a ON a.session_id=s.id AND a.turn_id=u.turn_id
            WHERE s.id=? AND w.local_id=? AND w.state='ready'
              AND coalesce(w.hosting_server_url,'') IN ('','/')
              AND s.status='idle' AND s.closed_at IS NULL AND s.queue_paused_at IS NULL
              AND a.rowid>u.cursor AND a.role='assistant' AND a.cancelled_at IS NULL
              AND CASE WHEN json_valid(a.content) THEN json_extract(a.content,'$.type') END='result'
              AND NOT EXISTS (
                  SELECT 1 FROM session_messages pending
                  WHERE pending.session_id=s.id AND pending.role='user'
                    AND pending.sent_at IS NULL AND pending.cancelled_at IS NULL
              )
              AND NOT EXISTS (
                  SELECT 1 FROM session_messages_outbox pending
                  WHERE pending.session_id=s.id
                    AND pending.state IN ('waiting','uploading','ready','sending')
              )
            ORDER BY a.rowid DESC LIMIT 1
            """,
            (session["id"], session["id"], session["workspace_id"]),
        )
        if not rows:
            return False
        row = rows[0]
        live = json.loads(row["live_state"])
        event = normalize({**row, "role": "assistant"})["event"]
        # ps exposes lstart only to whole seconds. Do not accept that same second.
        return bool(
            isinstance(live, dict)
            and live.get("status") == "idle"
            and live.get("backgroundTasks") == []
            and live.get("pendingSteerMessageIds") == []
            and not live.get("activeQuestions")
            and event.get("kind") == "result"
            and not (event.get("foreign") or event.get("nested"))
            and started_at + 1
            <= _timestamp(row["input_at"])
            <= _timestamp(row["result_at"])
            <= _timestamp(row["live_state_updated_at"])
        )
    except (KeyError, TypeError, ValueError, sqlite3.Error):
        return False
