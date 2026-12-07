"""Cache reclamation in retained archived checkouts."""

import json
import os
import subprocess
from datetime import UTC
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


@pytest.mark.parametrize(
    "guard", [None, "opt-out", "active", "duplicate", "wrong-parent", "later-registration"]
)
def test_archive_claude_subagent_caches(checkout, monkeypatch, tmp_path, guard):
    from datetime import datetime

    from slack_conductor.headless import claude_archive as archive

    config, session, parent = checkout
    config.archive_claude_subagent_caches = guard != "opt-out"
    native = "01234567-0123-0123-0123-0123456789ab"
    agent = "a1234567890123456"
    tool = "toolu_created_child"
    session.update(engine="claude", native_id=native)
    child = config.repo / ".claude" / "worktrees" / f"agent-{agent}"
    _git(config.repo, "worktree", "add", "-b", f"worktree-agent-{agent}", str(child))
    _git(child, "checkout", "--detach")
    _write(child / "readme", "my edit")
    env = _write(child / ".env", "personal")
    untracked = _write(child / "notes", "keep")
    cache = _write(child / "node_modules" / "pkg", "regenerate")
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    project = archive.project_directory(parent)
    agent_dir = project / native / "subagents"
    meta = _write(
        agent_dir / f"agent-{agent}.meta.json",
        json.dumps(
            {
                "spawnedWithWorktree": True,
                "finished": True,
                "worktreePath": str(child),
                "worktreeBranch": f"worktree-agent-{agent}",
                "toolUseId": tool,
            }
        ),
    )
    if guard == "duplicate":
        _write(project / "other-session" / "subagents" / meta.name, meta.read_text())
    _write(
        project / f"{native}.jsonl",
        json.dumps(
            {
                "type": "user",
                "sessionId": native,
                "cwd": str(parent if guard != "wrong-parent" else config.repo),
                "isSidechain": False,
                "toolUseResult": {"agentId": agent},
                "message": {"content": [{"type": "tool_result", "tool_use_id": tool}]},
            }
        ),
    )
    gitdir = archive._registered_git_dir(config.repo, child)
    initial_head = (gitdir / "logs/HEAD").read_text().splitlines()[0]
    registered_time = int(initial_head.split("> ", 1)[1].split()[0])
    started = registered_time - 5 if guard == "later-registration" else registered_time
    _write(
        agent_dir / f"agent-{agent}.jsonl",
        json.dumps(
            {
                "sessionId": native,
                "cwd": str(child),
                "agentId": agent,
                "isSidechain": True,
                "timestamp": datetime.fromtimestamp(started, tz=UTC).isoformat(),
            }
        ),
    )
    proc = tmp_path / "proc"
    _write(proc / "self/mountinfo", "42 1 0:25 / / rw - overlay overlay rw\n")
    if guard == "active":
        (proc / "5000" / "fd").mkdir(parents=True)
        (proc / "5000" / "fd" / "5").symlink_to(cache)
    monkeypatch.setattr(archive, "_PROC", proc)
    monkeypatch.setattr(archive, "_docker_uses", lambda _: False)
    monkeypatch.setattr(archive.sys, "platform", "linux")

    summary = archive.reclaim_claude_subagent_caches(config, session)

    assert (summary is None) == (guard is not None)
    assert cache.exists() == (guard is not None)
    assert (child / "readme").read_text() == "my edit"
    assert env.read_text() == "personal"
    assert untracked.read_text() == "keep"
    assert archive._registered_git_dir(config.repo, child) == gitdir


@pytest.mark.parametrize("bind", ["nested", "ancestor", "unrelated", "error"])
def test_claude_archive_detects_docker_binds(tmp_path, monkeypatch, bind):
    from slack_conductor.headless import claude_archive as archive

    path = tmp_path / "repo" / "child"
    socket = _write(tmp_path / "docker.sock")
    monkeypatch.setenv("DOCKER_HOST", f"unix://{socket}")
    original_stat = Path.stat

    def socket_stat(candidate, **kwargs):
        if candidate != socket and candidate.name == "docker.sock":
            raise FileNotFoundError
        return original_stat(candidate, **kwargs)

    monkeypatch.setattr(Path, "stat", socket_stat)

    def docker(args, **kwargs):
        assert args[:2] == ["docker", f"--host=unix://{socket}"]
        if bind == "error":
            raise subprocess.CalledProcessError(1, args)
        if args[2] == "ps":
            return "a" * 64
        source = {
            "nested": path / "node_modules",
            "ancestor": path.parent,
            "unrelated": tmp_path / "another" / "child",
        }[bind]
        return json.dumps([{"Mounts": [{"Type": "bind", "Source": str(source)}]}])

    monkeypatch.setattr(subprocess, "check_output", docker)
    if bind == "error":
        with pytest.raises(subprocess.CalledProcessError):
            archive._docker_uses(path)
    else:
        assert archive._docker_uses(path) == (bind != "unrelated")
