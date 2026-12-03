"""Durable link updates for posted Slack session listings."""

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

ThreadKey = tuple[str, str]


@dataclass(frozen=True)
class PendingListing:
    channel: str
    ts: str
    text: str
    previous_targets: dict[ThreadKey, str]
    targets: dict[ThreadKey, str]
    needs_resolution: frozenset[ThreadKey]
    _revision: int
    _target_revisions: dict[ThreadKey, int]


class SessionLinks:
    """Index posted links by Slack thread, with one worker editing listing messages."""

    def __init__(self, path):
        self.path = Path(path)
        self._request_lock = threading.Lock()
        self._active_requests = set()
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS listing_requests (
                    event_key TEXT PRIMARY KEY,
                    pages TEXT,
                    next_page INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS listings (
                    channel TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    text TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0,
                    published_revision INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (channel, ts)
                );
                CREATE TABLE IF NOT EXISTS listing_targets (
                    channel TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    source_channel TEXT NOT NULL,
                    root_ts TEXT NOT NULL,
                    published_anchor TEXT NOT NULL,
                    desired_anchor TEXT NOT NULL,
                    needs_resolution INTEGER NOT NULL DEFAULT 0,
                    revision INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (channel, ts, source_channel, root_ts),
                    FOREIGN KEY (channel, ts) REFERENCES listings(channel, ts) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS listing_targets_by_source
                    ON listing_targets(source_channel, root_ts);
            """)
        self.path.chmod(0o600)

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    @contextmanager
    def claim_request(self, event_key: str):
        """Prevent concurrent handlers from rendering or posting the same request."""
        with self._request_lock:
            claimed = event_key not in self._active_requests
            if claimed:
                self._active_requests.add(event_key)
        try:
            yield claimed
        finally:
            if claimed:
                with self._request_lock:
                    self._active_requests.remove(event_key)

    def request_response(self, event_key: str):
        """Read the saved response, with an empty page list marking completed delivery."""
        with self._connect() as db:
            row = db.execute(
                "SELECT pages, next_page FROM listing_requests WHERE event_key=?", (event_key,)
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["pages"]) if row["pages"] else [], row["next_page"]

    def save_request_response(self, event_key: str, pages: list[str]):
        with self._connect() as db:
            db.execute(
                "INSERT INTO listing_requests (event_key, pages) VALUES (?, ?)",
                (event_key, json.dumps(pages)),
            )

    def record_request_page(self, event_key: str, next_page: int, *, complete: bool):
        with self._connect() as db:
            db.execute(
                """
                UPDATE listing_requests SET next_page=?, pages=CASE WHEN ? THEN NULL ELSE pages END
                WHERE event_key=?
                """,
                (next_page, complete, event_key),
            )

    def remember(self, channel: str, ts: str, text: str, targets: Mapping[ThreadKey, str]):
        """Save a newly posted listing and its currently published anchors."""
        if not targets:
            return
        with self._connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO listings (channel, ts, text) VALUES (?, ?, ?)",
                (channel, ts, text),
            )
            if inserted.rowcount:
                db.executemany(
                    """
                    INSERT INTO listing_targets
                        (channel, ts, source_channel, root_ts, published_anchor, desired_anchor)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        (channel, ts, source, root, anchor, anchor)
                        for (source, root), anchor in targets.items()
                    ),
                )

    def observe(self, channel: str, root_ts: str | None, reply_ts: str, *, deleted=False) -> bool:
        """Record changes to indexed threads. Slack timestamps have a fixed-width format."""
        if reply_ts == root_ts or (root_ts is None and not deleted):
            return False
        with self._connect() as db:
            if deleted:
                # While a lookup is pending, a deletion can invalidate a replacement
                # anchor we have yet to learn from Slack.
                updated = db.execute(
                    """
                    UPDATE listing_targets
                    SET needs_resolution=1, revision=revision+1
                    WHERE source_channel=? AND (root_ts=? OR ? IS NULL)
                      AND root_ts!=?
                      AND (desired_anchor=? OR published_anchor=?
                           OR (root_ts=? AND needs_resolution=1))
                    RETURNING channel, ts
                    """,
                    (channel, root_ts, root_ts, reply_ts, reply_ts, reply_ts, root_ts),
                ).fetchall()
            else:
                updated = db.execute(
                    """
                    UPDATE listing_targets
                    SET desired_anchor=?, revision=revision+1
                    WHERE source_channel=? AND root_ts=? AND desired_anchor < ?
                    RETURNING channel, ts
                    """,
                    (reply_ts, channel, root_ts, reply_ts),
                ).fetchall()
            db.executemany(
                "UPDATE listings SET revision=revision+1 WHERE channel=? AND ts=?",
                updated,
            )
            return bool(updated)

    def reconcile(self, channel: str | None = None, ts: str | None = None):
        """Request fresh Slack metadata after reconnect, or for one newly posted page."""
        if (channel is None) != (ts is None):
            raise ValueError("Specify both listing channel and timestamp")
        with self._connect() as db:
            db.execute(
                """
                UPDATE listing_targets SET needs_resolution=1, revision=revision+1
                WHERE (channel=? AND ts=?) OR ? IS NULL
                """,
                (channel, ts, channel),
            )
            db.execute(
                """
                UPDATE listings SET revision=revision+1, retry_at=0
                WHERE (channel=? AND ts=?) OR ? IS NULL
                """,
                (channel, ts, channel),
            )

    def resolve_thread(self, key: ThreadKey, lookup: Callable[[str, str], str | None]):
        """Resolve a thread once for its waiting pages, preserving concurrent events."""
        with self._connect() as db:
            waiting = db.execute(
                """
                SELECT channel, ts, revision FROM listing_targets
                WHERE source_channel=? AND root_ts=? AND needs_resolution=1
                """,
                key,
            ).fetchall()
        if not waiting:
            return

        anchor = lookup(*key)
        with self._connect() as db:
            for channel, ts, revision in waiting:
                updated = db.execute(
                    """
                    UPDATE listing_targets SET desired_anchor=COALESCE(?, desired_anchor),
                        needs_resolution=0, revision=revision+1
                    WHERE channel=? AND ts=? AND source_channel=? AND root_ts=?
                      AND revision=? AND needs_resolution=1
                    """,
                    (anchor, channel, ts, *key, revision),
                )
                if updated.rowcount:
                    db.execute(
                        "UPDATE listings SET revision=revision+1 WHERE channel=? AND ts=?",
                        (channel, ts),
                    )

    def next_pending(self) -> PendingListing | None:
        with self._connect() as db:
            db.execute("BEGIN")
            listing = db.execute(
                """
                SELECT channel, ts, text, revision FROM listings
                WHERE revision > published_revision AND retry_at <= ?
                ORDER BY retry_at, ts, channel LIMIT 1
                """,
                (time.time(),),
            ).fetchone()
            if listing is None:
                return None
            targets = {
                (row["source_channel"], row["root_ts"]): row
                for row in db.execute(
                    "SELECT * FROM listing_targets WHERE channel=? AND ts=?",
                    (listing["channel"], listing["ts"]),
                )
            }
            return PendingListing(
                channel=listing["channel"],
                ts=listing["ts"],
                text=listing["text"],
                previous_targets={key: row["published_anchor"] for key, row in targets.items()},
                targets={key: row["desired_anchor"] for key, row in targets.items()},
                needs_resolution=frozenset(
                    key for key, row in targets.items() if row["needs_resolution"]
                ),
                _revision=listing["revision"],
                _target_revisions={key: row["revision"] for key, row in targets.items()},
            )

    def acknowledge(
        self, pending: PendingListing, text: str, targets: Mapping[ThreadKey, str]
    ) -> bool:
        """Save what Slack received and preserve changes observed during the edit."""
        if targets.keys() != pending.targets.keys():
            raise ValueError("Updated listing must supply every indexed thread")
        with self._connect() as db:
            saved = db.execute(
                """
                UPDATE listings SET text=?, published_revision=?, retry_at=?
                WHERE channel=? AND ts=? AND published_revision < ?
                """,
                (
                    text,
                    pending._revision,
                    time.time(),
                    pending.channel,
                    pending.ts,
                    pending._revision,
                ),
            )
            if not saved.rowcount:
                return False
            for (source, root), anchor in targets.items():
                revision = pending._target_revisions[source, root]
                db.execute(
                    """
                    UPDATE listing_targets SET published_anchor=?,
                        desired_anchor=CASE WHEN revision=? THEN ? ELSE desired_anchor END,
                        needs_resolution=CASE WHEN revision=? THEN 0 ELSE needs_resolution END
                    WHERE channel=? AND ts=? AND source_channel=? AND root_ts=?
                    """,
                    (anchor, revision, anchor, revision, pending.channel, pending.ts, source, root),
                )
            return True

    def retry(self, pending: PendingListing, delay_seconds: float):
        with self._connect() as db:
            db.execute(
                """
                UPDATE listings SET retry_at=? WHERE channel=? AND ts=?
                AND published_revision < ?
                """,
                (time.time() + delay_seconds, pending.channel, pending.ts, pending._revision),
            )

    def forget(self, channel: str, ts: str):
        with self._connect() as db:
            db.execute("DELETE FROM listings WHERE channel=? AND ts=?", (channel, ts))
