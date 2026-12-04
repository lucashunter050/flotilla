import json
import sqlite3
from contextlib import closing
from pathlib import Path

from ..runtime_events import classify as classify_event
from .events import normalize
from .transcript import EVENT_OFFSET, transcript_cte

ACCEPTED_INPUT = f"(rowid<{EVENT_OFFSET} OR role<>'user' OR sent_at IS NOT NULL)"


class ConductorDB:
    def __init__(self, path: Path):
        self.path = path

    def query(self, sql, args=()):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            return [dict(row) for row in conn.execute(sql, args)]

    def transcript_query(self, sid, sql, args=(), *, stream=False):
        """Query the session-scoped transcript through the same read-only snapshot."""
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN")
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('session_events','session_messages')"
                )
            }
            cte = transcript_cte(tables)
            # Queue changes are available to delivery checks without becoming
            # accepted input in the runtime event stream.
            if stream:
                where = f" WHERE {ACCEPTED_INPUT}" if "session_events" in tables else ""
                cte += f", stream AS (SELECT * FROM transcript{where})"
            sql = sql.lstrip()
            statement = (
                f"WITH {cte}, {sql[5:]}" if sql.upper().startswith("WITH ") else f"WITH {cte} {sql}"
            )
            return [dict(row) for row in conn.execute(statement, (sid, *args))]

    def one(self, sql, args=()):
        rows = self.query(sql, args)
        if not rows:
            raise RuntimeError("Conductor record no longer exists")
        return rows[0]

    def workspace(self, wid):
        # Bridge identities are local; Conductor's separate id can identify a remote workspace.
        workspace = self.one("SELECT local_id AS id,* FROM workspaces WHERE local_id=?", (wid,))
        project_id = workspace.get("project_id")
        if project_id:
            members = self.query(
                "SELECT repository_id FROM project_repositories WHERE project_id=?", (project_id,)
            )
            workspace["repository_id"] = members[0]["repository_id"] if len(members) == 1 else None
        return workspace

    def session(self, sid):
        return self.one("SELECT * FROM sessions WHERE id=?", (sid,))

    def cursor(self, sid):
        return self.transcript_query(
            sid, "SELECT coalesce(max(rowid),0) AS n FROM stream", stream=True
        )[0]["n"]

    def messages(self, sid, after, limit=None):
        # Timestamps can collide. rowid gives insertion order; unsent queue rows
        # are matched independently because Conductor can update them in place.
        rows = self.transcript_query(
            sid,
            "SELECT rowid AS seq,* FROM stream "
            "WHERE rowid>? ORDER BY rowid" + (" LIMIT ?" if limit else ""),
            (after, limit) if limit else (after,),
            stream=True,
        )
        for row in rows:
            if row.get("role") != "assistant":
                continue
            try:
                event = json.loads(row["content"])
            except (ValueError, TypeError):
                continue
            if (
                isinstance(event, dict)
                and event.get("type") == "result"
                and event.get("result") == "end_turn"
                and not event.get("is_error")
                and ConductorDB.session(self, sid).get("agent_type") == "acp"
            ):
                # ACP's stop reason is a completion boundary, not the answer.
                # Preserve the preceding assistant text, as for Codex completions.
                row["content"] = json.dumps({**event, "result": None})
        return [{**row, "event": normalize(row)["event"]} for row in rows]

    def has_user_messages(self, sid):
        """An accepted outbox message freezes initial configuration too."""
        return bool(
            self.transcript_query(sid, "SELECT id FROM transcript WHERE role='user' LIMIT 1")
            or self.query(
                "SELECT message_id FROM session_messages_outbox WHERE session_id=? LIMIT 1", (sid,)
            )
        )

    def has_later_turn(self, sid, after, own_turn):
        """Whether a sent user message has started another turn after this result."""
        return bool(
            self.transcript_query(
                sid,
                "SELECT rowid FROM transcript WHERE rowid>? "
                "AND role='user' AND sent_at IS NOT NULL AND turn_id IS NOT NULL "
                "AND turn_id!=? LIMIT 1",
                (after, own_turn),
            )
        )

    def latest_turn(self, sid):
        rows = self.transcript_query(
            sid,
            "SELECT turn_id FROM transcript WHERE role='user' "
            "AND sent_at IS NOT NULL AND cancelled_at IS NULL ORDER BY rowid DESC LIMIT 1",
        )
        return rows[0]["turn_id"] if rows else None

    def pickup(self, sid, prompt):
        rows = self.transcript_query(
            sid,
            "SELECT rowid AS seq,* FROM transcript "
            "WHERE role='user' AND content=? AND sent_at IS NOT NULL "
            "AND cancelled_at IS NULL AND turn_id IS NOT NULL ORDER BY rowid LIMIT 1",
            (prompt,),
        )
        return rows[0] if rows else None

    def pickup_message(self, sid, message_id):
        rows = self.transcript_query(
            sid,
            "SELECT rowid AS seq,* FROM transcript WHERE id=? "
            "AND role='user' AND sent_at IS NOT NULL AND cancelled_at IS NULL "
            "AND turn_id IS NOT NULL ORDER BY rowid LIMIT 1",
            (message_id,),
        )
        return rows[0] if rows else None

    def pending(self, sid, prompt):
        if self.transcript_query(
            sid,
            "SELECT id FROM transcript WHERE role='user' "
            "AND content=? AND sent_at IS NULL AND cancelled_at IS NULL",
            (prompt,),
        ):
            return True
        if not self.query(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='session_messages_outbox'"
        ):
            return False
        for row in self.query(
            "SELECT delivery_payload FROM session_messages_outbox WHERE session_id=? "
            "AND state IN ('waiting','uploading','ready','sending')",
            (sid,),
        ):
            try:
                payload = json.loads(row["delivery_payload"])
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and payload.get("message") == prompt:
                return True
        return False


def classify(row):
    return classify_event(normalize(row))
