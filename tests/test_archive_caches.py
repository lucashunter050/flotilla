"""Cache reclamation in retained archived checkouts."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from slack_conductor.headless.archive import reclaim_worktree


def _git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


@pytest.fixture
def checkout(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "readme").write_text("original")
    (repo / ".gitignore").write_text("node_modules/\n.venv/\n.env\n")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "init")
    session_id = "archive-cache"
    path = tmp_path / "headless-sessions" / session_id
    _git(repo, "worktree", "add", "--detach", str(path))
    config = SimpleNamespace(
        workspace_root=tmp_path, repo=repo, archive_cache_dirs=["node_modules", ".venv"]
    )
    return config, {"id": session_id, "path": path}, path


def _write(path, content="generated"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


@pytest.mark.parametrize("edited_env", [False, True])
def test_archive_reclaims_caches_and_retains_local_files(checkout, tmp_path, edited_env):
    config, session, path = checkout
    config.archive_env_source = _write(tmp_path / "canonical.env", "canonical")
    env_text = "private edit" if edited_env else "canonical"
    env = _write(path / ".env", env_text)
    tracked = path / "readme"
    untracked = path / "report"
    if not edited_env:
        _write(tracked, "edited")
        _write(untracked, "notes")
    npm_cache = _write(path / "nested" / "node_modules" / "package")
    python_cache = _write(path / ".venv" / "package")

    warning = reclaim_worktree(config, session)

    assert "Removed 2 regenerable cache directories." in warning
    assert not npm_cache.parent.exists()
    assert not python_cache.parent.exists()
    if not edited_env:
        assert tracked.read_text() == "edited"
        assert untracked.read_text() == "notes"
    assert env.read_text() == env_text


@pytest.mark.parametrize(
    "protected_kind", ["unignored", "tracked", "staged-deletion", "git", "bare"]
)
def test_archive_reclaims_only_the_other_cache(checkout, protected_kind):
    config, session, path = checkout
    protected = _write(path / "node_modules" / "local", "local work")
    disposable = _write(path / ".venv" / "generated")
    if protected_kind == "unignored":
        (path / ".gitignore").write_text("node_modules/*\n!node_modules/local\n.venv/\n")
        _write(protected.parent / "generated")
    elif protected_kind in ("tracked", "staged-deletion"):
        _git(path, "add", "-f", str(protected))
        if protected_kind == "staged-deletion":
            _git(
                path,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-qm",
                "cache file",
            )
            _git(path, "rm", "--cached", str(protected))
    else:
        flags = ["--bare"] if protected_kind == "bare" else []
        _git(path, "init", "-q", *flags, str(protected.parent / "local-repo"))

    warning = reclaim_worktree(config, session)

    assert "Removed 1 regenerable cache directory." in warning
    assert protected.read_text() == "local work"
    assert not disposable.parent.exists()


def test_archive_preserves_cache_with_symlink_ancestor(checkout, tmp_path):
    config, session, path = checkout
    external = _write(tmp_path / "external" / "node_modules" / "package", "external")
    (path / "linked").symlink_to(external.parent.parent, target_is_directory=True)
    disposable = _write(path / ".venv" / "generated")

    warning = reclaim_worktree(config, session)

    assert "Removed 1 regenerable cache directory." in warning
    assert external.read_text() == "external"
    assert (path / "linked").is_symlink()
    assert not disposable.parent.exists()


@pytest.mark.parametrize("blocker", ["hidden-index", "mount"])
def test_archive_does_not_remove_cache_when_checkout_cannot_be_verified(
    checkout, blocker, monkeypatch
):
    config, session, path = checkout
    disposable = _write(path / ".venv" / "generated")
    if blocker == "hidden-index":
        _git(path, "update-index", "--assume-unchanged", "readme")
        _write(path / "readme", "edited")
    else:
        read_bytes = Path.read_bytes
        mount = os.fsencode(disposable.parent.resolve()).replace(b" ", rb"\040")

        def read_mountinfo(candidate):
            if candidate == Path("/proc/self/mountinfo"):
                return b"42 1 0:25 / " + mount + b" rw - overlay overlay rw\n"
            return read_bytes(candidate)

        monkeypatch.setattr("slack_conductor.headless.archive.sys.platform", "linux")
        monkeypatch.setattr(Path, "read_bytes", read_mountinfo)

    warning = reclaim_worktree(config, session)

    assert ("hides local changes" if blocker == "hidden-index" else "mount point") in warning
    assert disposable.read_text() == "generated"
