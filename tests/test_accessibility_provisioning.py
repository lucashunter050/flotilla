import base64
import sqlite3
import subprocess
from contextlib import closing
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from slack_conductor.conductor.accessibility import (
    AccessibilityRejected,
    AccessibilityUnconfirmed,
    _Composer,
)
from slack_conductor.conductor.provisioning import MARKER_NAME, AccessibilityProvisioning


def write(config, sql, args=()):
    with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
        conn.execute(sql, args)


@pytest.fixture
def config(tmp_path):
    config = SimpleNamespace(
        state_dir=tmp_path / "state",
        conductor_db=tmp_path / "conductor.sqlite",
        repo=tmp_path / "repo",
        workspace_root=tmp_path / "workspaces",
    )
    with closing(sqlite3.connect(config.conductor_db)) as conn, conn:
        conn.executescript("""
            CREATE TABLE repos (id TEXT, name TEXT, root_path TEXT);
            CREATE TABLE project_repositories (project_id TEXT, repository_id TEXT);
            CREATE TABLE workspaces (
                local_id TEXT, project_id TEXT, workspace_path TEXT, active_session_id TEXT,
                state TEXT, hosting_server_url TEXT
            );
            CREATE TABLE sessions (
                id TEXT, workspace_id TEXT, status TEXT, closed_at TEXT, is_hidden INTEGER DEFAULT 0
            );
            CREATE TABLE session_messages (id TEXT, session_id TEXT, role TEXT);
            CREATE TABLE session_messages_outbox (message_id TEXT, session_id TEXT);
            CREATE TABLE attachments (session_id TEXT, is_draft INTEGER);
            INSERT INTO project_repositories VALUES ('project', 'repo');
        """)
        conn.execute("INSERT INTO repos VALUES ('repo', 'test repo', ?)", (str(config.repo),))
    return config


def workspace(
    config, marker, wid="workspace", *, project="project", parent=None, symlink=None, active=True
):
    root = parent or config.workspace_root
    path = root / wid
    attachment = path / ".context" / "attachments" / "random" / MARKER_NAME
    attachment.parent.mkdir(parents=True)
    if symlink is None:
        attachment.write_bytes(marker)
    else:
        attachment.symlink_to(symlink)
    sid = f"{wid}-chat"
    write(
        config,
        "INSERT INTO workspaces VALUES (?, ?, ?, ?, 'ready', NULL)",
        (wid, project, str(path), sid if active else None),
    )
    write(
        config, "INSERT INTO sessions (id, workspace_id, status) VALUES (?, ?, 'idle')", (sid, wid)
    )
    return {"workspace_id": wid, "session_id": sid}


def decode(url):
    parsed = urlsplit(url)
    assert (parsed.scheme, parsed.netloc, parsed.path) == ("conductor", "async", "")
    args = parse_qs(parsed.query)
    assert args.keys() == {"repo", "plan"}
    assert args["repo"] == ["test repo"]
    marker = base64.b64decode(args["plan"][0], validate=True)
    assert len(marker) == 65 and marker.endswith(b"\n")
    assert all(byte in b"0123456789abcdef" for byte in marker[:-1])
    return marker


@pytest.mark.parametrize("active", [True, False])
def test_uncertain_open_is_reconciled_after_restart_without_second_open(config, active):
    opens = []

    def open_url(url):
        opens.append(decode(url))
        raise subprocess.TimeoutExpired("open", 5)

    first = AccessibilityProvisioning(config, open_url=open_url, receipt_timeout=0)
    with pytest.raises(AccessibilityUnconfirmed, match="creation"):
        first.create("command-that-must-not-leak")
    assert len(opens) == 1
    expected = workspace(config, opens[0], active=active)
    restarted = AccessibilityProvisioning(config, open_url=open_url, receipt_timeout=0)
    assert restarted.create("command-that-must-not-leak") == expected
    assert restarted.create("command-that-must-not-leak") == expected
    assert len(opens) == 1


def test_rejects_non_unique_configured_repo_name_before_opening(config):
    write(config, "INSERT INTO repos VALUES ('other', 'test repo', '/elsewhere')")
    opens = []
    adapter = AccessibilityProvisioning(config, open_url=opens.append, receipt_timeout=0)
    with pytest.raises(AccessibilityRejected, match="ambiguous"):
        adapter.create("command")
    assert not opens


def test_ignores_wrong_repo_roots_and_symlinks(config, tmp_path):
    def open_url(url):
        marker = decode(url)
        outside = tmp_path / "outside"
        workspace(config, marker, "outside", parent=outside)
        workspace(config, marker, "wrong-project", project="wrong")
        original = outside / "outside" / ".context" / "attachments" / "random" / MARKER_NAME
        workspace(config, marker, "symlink", symlink=original)
        workspace(config, marker + b"edited", "modified")

    adapter = AccessibilityProvisioning(config, open_url=open_url, receipt_timeout=0)
    with pytest.raises(AccessibilityUnconfirmed, match="creation"):
        adapter.create("command")


def test_rejects_multiple_exact_markers(config):
    def open_url(url):
        marker = decode(url)
        workspace(config, marker, "first")
        workspace(config, marker, "second")

    adapter = AccessibilityProvisioning(config, open_url=open_url, receipt_timeout=0)
    with pytest.raises(AccessibilityUnconfirmed, match="More than one"):
        adapter.create("command")


class Composer:
    remove = "remove-marker"
    change = False
    clears = False
    presses = 0

    def open(self, *target):
        assert target == ("project", "workspace", "workspace-chat")

    def provision_view(self, *target):
        assert target == ("project", "workspace", "workspace-chat", MARKER_NAME)
        if self.change:
            raise AccessibilityRejected("user edited")
        return "editor", self.remove

    def press(self, button):
        assert button == "remove-marker"
        self.presses += 1
        if self.clears:
            self.remove = None
        raise RuntimeError("AX reply lost")


@pytest.mark.parametrize(
    "change",
    [
        "INSERT INTO sessions (id, workspace_id, status) VALUES ('other', 'workspace', 'idle')",
        "UPDATE workspaces SET active_session_id='other'",
        "UPDATE sessions SET closed_at='closed'",
        "UPDATE sessions SET is_hidden=1",
        "UPDATE sessions SET status='working'",
    ],
)
def test_rejects_ineligible_initial_session_with_unset_pointer(config, change):
    def open_url(url):
        workspace(config, decode(url), active=False)
        write(config, change)

    adapter = AccessibilityProvisioning(config, open_url=open_url, receipt_timeout=0)
    with pytest.raises(AccessibilityUnconfirmed, match="creation"):
        adapter.create("command")


@pytest.mark.parametrize(
    "change",
    [
        "INSERT INTO sessions (id, workspace_id, status) VALUES ('other', 'workspace', 'idle')",
        "UPDATE workspaces SET active_session_id='other'",
        "UPDATE sessions SET closed_at='closed'",
    ],
)
def test_revalidates_initial_session_before_removing_plan(config, change):
    class ChangingComposer(Composer):
        def provision_view(self, *target):
            write(config, change)
            return super().provision_view(*target)

    ax = ChangingComposer()
    adapter = AccessibilityProvisioning(
        config,
        ax=ax,
        open_url=lambda url: workspace(config, decode(url), active=False),
        receipt_timeout=0,
    )
    receipt = adapter.create("command")
    with pytest.raises(AccessibilityRejected, match="pristine"):
        adapter.prepare_first_delivery(**receipt)
    assert ax.presses == 0


@pytest.mark.parametrize("active", [True, False])
def test_removal_is_exact_and_reconciles_without_second_press(config, active):
    ax = Composer()
    adapter = AccessibilityProvisioning(
        config,
        ax=ax,
        open_url=lambda url: workspace(config, decode(url), active=active),
        receipt_timeout=0,
    )
    adapter.prepare_first_delivery("legacy", "legacy-chat")
    receipt = adapter.create("command")
    with pytest.raises(AccessibilityRejected, match="different chat"):
        adapter.prepare_first_delivery(receipt["workspace_id"], "other")
    ax.change = True
    with pytest.raises(AccessibilityRejected, match="user edited"):
        adapter.prepare_first_delivery(**receipt)
    assert ax.presses == 0
    ax.change = False
    with pytest.raises(AccessibilityUnconfirmed, match="removal"):
        adapter.prepare_first_delivery(**receipt)
    with pytest.raises(AccessibilityUnconfirmed, match="removal"):
        adapter.prepare_first_delivery(**receipt)
    assert ax.presses == 1
    ax.remove = None
    adapter.prepare_first_delivery(**receipt)
    ax.change = True
    adapter.prepare_first_delivery(**receipt)
    assert ax.presses == 1


@pytest.mark.parametrize(
    ("draft", "labels", "approved"),
    [
        (f"\n{MARKER_NAME} ", [f"Remove {MARKER_NAME}"], True),
        (f"human draft\n{MARKER_NAME} ", [f"Remove {MARKER_NAME}"], False),
        (f"\n{MARKER_NAME} ", [f"Remove {MARKER_NAME}", "Remove photo"], False),
        (f"\n{MARKER_NAME} ", ["Remove another file"], False),
        ("", [], True),
    ],
)
def test_composer_requires_exact_rendered_marker_and_no_other_edits(draft, labels, approved):
    ax = _Composer.__new__(_Composer)
    ax._inspect = lambda *_: (
        "editor",
        "send",
        draft,
        [(i, [label]) for i, label in enumerate(labels)],
    )
    ax.enabled = lambda button: bool(labels)
    if approved:
        assert ax.provision_view("project", "workspace", "chat", MARKER_NAME) == (
            "editor",
            0 if labels else None,
        )
    else:
        with pytest.raises(AccessibilityRejected):
            ax.provision_view("project", "workspace", "chat", MARKER_NAME)
