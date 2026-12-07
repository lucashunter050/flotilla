"""Provision local Conductor workspaces through the documented async plan link."""

import base64
import errno
import fcntl
import os
import secrets
import sqlite3
import stat
import subprocess
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlencode

from .accessibility import AccessibilityRejected, AccessibilityUnconfirmed, _Composer
from .db import ConductorDB

MARKER_NAME = "[ASYNC]-plan.md"
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _open_url(url):
    from .inspector import Inspector

    if Inspector.unattended():
        raise AccessibilityRejected("The Mac desktop is unavailable")
    subprocess.run(["/usr/bin/open", "-g", url], check=True, timeout=5)


def _marker_paths(root, directory, marker):
    """Read only the exact small marker from immediate, non-symlink attachment directories."""
    found = []
    candidates = 0
    try:
        with (
            _directory(root) as parent,
            _directory(directory, parent) as workspace,
            _directory(".context", workspace) as context,
            _directory("attachments", context) as attachments,
            os.scandir(attachments) as entries,
        ):
            for child in entries:
                if not child.is_dir(follow_symlinks=False):
                    continue
                try:
                    with _directory(child.name, attachments) as folder:
                        metadata = os.stat(MARKER_NAME, dir_fd=folder, follow_symlinks=False)
                        candidates += 1
                        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != len(marker):
                            continue
                        fd = os.open(
                            MARKER_NAME,
                            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                            dir_fd=folder,
                        )
                        with os.fdopen(fd, "rb") as stream:
                            metadata = os.fstat(fd)
                            if (
                                stat.S_ISREG(metadata.st_mode)
                                and metadata.st_size == len(marker)
                                and stream.read(len(marker) + 1) == marker
                            ):
                                found.append(child.name)
                except OSError as exc:
                    if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                        raise
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            raise
    if found and candidates != 1:
        raise AccessibilityUnconfirmed("The workspace contains multiple plan attachments")
    return found


@contextmanager
def _directory(path, parent=None):
    fd = os.open(path, _DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


class AccessibilityProvisioning:
    """Journal one async plan link per command, and remove only its pristine draft marker."""

    def __init__(self, config, *, ax=None, open_url=None, receipt_timeout=12):
        self.config = config
        self.db = ConductorDB(config.conductor_db)
        self.root = config.workspace_root.resolve()
        self.ax = ax
        self.open_url = open_url or _open_url
        self.receipt_timeout = receipt_timeout
        config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = config.state_dir / "accessibility-provisioning.sqlite"
        self.lock_path = config.state_dir / "accessibility-provisioning.lock"
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with self._journal() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS attempts (
                    command_id TEXT PRIMARY KEY,
                    repository_id TEXT NOT NULL,
                    root TEXT NOT NULL,
                    marker TEXT NOT NULL UNIQUE,
                    workspace_id TEXT UNIQUE,
                    session_id TEXT UNIQUE,
                    marker_directory TEXT,
                    draft_state TEXT NOT NULL DEFAULT 'staged'
                )
            """)

    @contextmanager
    def _journal(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA synchronous = FULL")
            yield conn

    @contextmanager
    def _locked(self):
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "w"):
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield

    def _repo(self):
        rows = self.db.query(
            "SELECT id,name FROM repos WHERE root_path=?", (str(self.config.repo),)
        )
        if len(rows) != 1 or not rows[0]["name"]:
            raise AccessibilityRejected("The configured Conductor repository is not unique")
        return rows[0]

    def _workspaces(self, repo):
        return self.db.query(
            "SELECT w.local_id AS id,w.workspace_path "
            "FROM workspaces w JOIN project_repositories p ON p.project_id=w.project_id "
            "WHERE p.repository_id=? AND w.state='ready' AND w.workspace_path IS NOT NULL "
            "AND (w.hosting_server_url IS NULL OR w.hosting_server_url IN ('','/')) "
            "AND (SELECT count(*) FROM project_repositories WHERE project_id=w.project_id)=1",
            (repo,),
        )

    def _initial_session(self, wid):
        sessions = self.db.query(
            "SELECT s.*,w.active_session_id FROM sessions s "
            "JOIN workspaces w ON w.local_id=s.workspace_id "
            "WHERE s.workspace_id=? AND s.closed_at IS NULL LIMIT 2",
            (wid,),
        )
        if len(sessions) != 1:
            return None
        session = sessions[0]
        active = session["active_session_id"]
        if active == session["id"]:
            return session
        if active is None and session["status"] == "idle" and not session.get("is_hidden"):
            return session
        return None

    def _markers(self, workspace, marker):
        path = Path(workspace["workspace_path"])
        if path.parent != self.root or path.name in ("", ".", ".."):
            return []
        return _marker_paths(self.root, path.name, (marker + "\n").encode("ascii"))

    def _receipt(self, attempt):
        return {"workspace_id": attempt["workspace_id"], "session_id": attempt["session_id"]}

    def _check_config(self, attempt, repo):
        if (attempt["repository_id"], attempt["root"]) != (repo, str(self.root)):
            raise AccessibilityRejected("Workspace command belongs to a different configuration")

    def _set_draft_state(self, attempt, state):
        with self._journal() as conn:
            conn.execute(
                "UPDATE attempts SET draft_state=? WHERE command_id=?",
                (state, attempt["command_id"]),
            )

    def create(self, command_id):
        if not command_id:
            raise ValueError("A workspace command ID is required")
        with self._locked():
            repo = self._repo()
            with self._journal() as conn:
                attempt = conn.execute(
                    "SELECT * FROM attempts WHERE command_id=?", (command_id,)
                ).fetchone()
            if attempt:
                self._check_config(attempt, repo["id"])
                if attempt["workspace_id"]:
                    return self._receipt(attempt)
                marker = attempt["marker"]
            else:
                if len(self.db.query("SELECT id FROM repos WHERE name=?", (repo["name"],))) != 1:
                    raise AccessibilityRejected("The Conductor repository name is ambiguous")
                marker = secrets.token_hex(32)
                with self._journal() as conn:
                    conn.execute(
                        "INSERT INTO attempts (command_id,repository_id,root,marker) VALUES (?,?,?,?)",
                        (command_id, repo["id"], str(self.root), marker),
                    )
                plan = base64.b64encode((marker + "\n").encode("ascii")).decode("ascii")
                try:
                    self.open_url(
                        "conductor://async?" + urlencode({"repo": repo["name"], "plan": plan})
                    )
                except AccessibilityRejected:
                    with self._journal() as conn:
                        conn.execute("DELETE FROM attempts WHERE command_id=?", (command_id,))
                    raise
                except (OSError, subprocess.SubprocessError):
                    # LaunchServices can receive the link before returning an error.
                    pass
            return self._reconcile(command_id, repo["id"], marker)

    def _reconcile(self, command_id, repo, marker):
        deadline = time.monotonic() + self.receipt_timeout
        while True:
            matches = [
                (workspace, folder)
                for workspace in self._workspaces(repo)
                for folder in self._markers(workspace, marker)
            ]
            if len(matches) > 1:
                raise AccessibilityUnconfirmed("More than one workspace marker matches the command")
            if matches:
                workspace, folder = matches[0]
                wid = workspace["id"]
                session = self._initial_session(wid)
                if session is not None:
                    sid = session["id"]
                    with self._journal() as conn:
                        try:
                            conn.execute(
                                "UPDATE attempts SET workspace_id=?,session_id=?,marker_directory=? "
                                "WHERE command_id=?",
                                (wid, sid, folder, command_id),
                            )
                        except sqlite3.IntegrityError as exc:
                            raise AccessibilityUnconfirmed(
                                "Conductor workspace already matches another command"
                            ) from exc
                    return {"workspace_id": wid, "session_id": sid}
            if time.monotonic() >= deadline:
                raise AccessibilityUnconfirmed("Conductor workspace creation is unconfirmed")
            time.sleep(0.1)

    def prepare_first_delivery(self, workspace_id, session_id):
        """Clear the known provisioning attachment without editing or sending the draft."""
        with self._locked():
            with self._journal() as conn:
                attempt = conn.execute(
                    "SELECT * FROM attempts WHERE workspace_id=?", (workspace_id,)
                ).fetchone()
            if attempt is None:
                return
            if attempt["session_id"] != session_id:
                raise AccessibilityRejected("Workspace command belongs to a different chat")
            self._check_config(attempt, self._repo()["id"])
            if attempt["draft_state"] == "cleared":
                return
            self._clear_draft(attempt)

    def _draft_target(self, attempt):
        wid, sid = attempt["workspace_id"], attempt["session_id"]
        workspace = self.db.workspace(wid)
        path = Path(workspace.get("workspace_path") or ".")
        session = self._initial_session(wid)
        if (
            workspace.get("repository_id") != attempt["repository_id"]
            or path.parent != self.root
            or workspace["state"] != "ready"
            or workspace.get("hosting_server_url") not in (None, "", "/")
            or session is None
            or session["id"] != sid
            or session.get("is_hidden")
            or session["status"] != "idle"
            or session.get("queue_paused_at")
            or self.db.has_user_messages(sid)
            or self.db.query(
                "SELECT 1 FROM attachments WHERE session_id=? AND is_draft=1 LIMIT 1", (sid,)
            )
        ):
            raise AccessibilityRejected("The initial Conductor chat is no longer pristine")
        return workspace, (workspace["project_id"], wid, sid)

    def _clear_draft(self, attempt):
        workspace, target = self._draft_target(attempt)
        ax = self.ax or _Composer()
        ax.open(*target)

        def inspect():
            return ax.provision_view(*target, MARKER_NAME)

        if attempt["draft_state"] == "staged":
            if self._markers(workspace, attempt["marker"]) != [attempt["marker_directory"]]:
                raise AccessibilityRejected("The original Conductor plan marker changed")
            editor, remove = inspect()
            if remove is None:
                raise AccessibilityRejected("The original Conductor plan attachment changed")
            self._set_draft_state(attempt, "removing")
            try:
                self._draft_target(attempt)
                if inspect() != (editor, remove):
                    raise AccessibilityRejected(
                        "Conductor draft changed before removing its marker"
                    )
            except AccessibilityRejected:
                self._set_draft_state(attempt, "staged")
                raise
            try:
                ax.press(remove)
            except RuntimeError:
                # An AX timeout may follow successful removal. Only confirm it.
                pass
        deadline = time.monotonic() + self.receipt_timeout
        while True:
            self._draft_target(attempt)
            if inspect()[1] is None:
                self._set_draft_state(attempt, "cleared")
                return
            if time.monotonic() >= deadline:
                raise AccessibilityUnconfirmed("Conductor plan attachment removal is unconfirmed")
            time.sleep(0.1)
