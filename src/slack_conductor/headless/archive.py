"""Reclaim clean session checkouts while preserving local work and Git history."""

import os
import re
import subprocess
import sys
from pathlib import Path


def _git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, timeout=10
    ).stdout


def _provisioned_env(config, env_file):
    source = getattr(config, "archive_env_source", None)
    return (
        source is not None
        and env_file.is_file()
        and not env_file.is_symlink()
        and source.is_file()
        and not source.resolve().is_relative_to(env_file.parent.resolve())
        and env_file.stat().st_size == source.stat().st_size
        and env_file.read_bytes() == source.read_bytes()
    )


def _mount_within(path, mountinfo):
    if not mountinfo:
        raise ValueError("Mount table is empty")
    for line in mountinfo.splitlines():
        fields = line.split(b" ")
        if len(fields) < 6 or not fields[4].startswith(b"/"):
            raise ValueError("Invalid mountinfo entry")
        encoded = fields[4]
        point = re.sub(rb"\\([0-7]{3})", lambda match: bytes([int(match[1], 8)]), encoded)
        if Path(os.fsdecode(point)).is_relative_to(path):
            return True
    return False


def _raise_walk_error(error):
    raise error


def _has_local_files(config, path, status, index):
    caches = set(getattr(config, "archive_cache_dirs", ()))
    cache_roots = set()
    entries = status.rstrip(b"\0").split(b"\0") if status else ()
    for entry in entries:
        if not entry.startswith(b"!! "):
            return True
        relative = Path(os.fsdecode(entry[3:]))
        candidate = path / relative
        if relative == Path(".env") and _provisioned_env(config, candidate):
            continue
        candidates = list(reversed(relative.parents))
        if entry.endswith(b"/"):
            candidates.append(relative)
        root = next((parent for parent in candidates if parent.name in caches), None)
        if root is None:
            return True
        cache_roots.add(root)
    resolved_path = path.resolve()
    tracked = [entry[2:] for entry in index if entry]
    for root in cache_roots:
        candidate = path / root
        prefix = os.fsencode(root) + b"/"
        if (
            not candidate.is_dir()
            or candidate.resolve() != resolved_path / root
            or any(entry.startswith(prefix) for entry in tracked)
        ):
            return True
        for _, directories, files in os.walk(candidate, onerror=_raise_walk_error):
            if ".git" in directories or ".git" in files:
                return True
            if "HEAD" in files and "objects" in directories and "refs" in directories:
                return True
    return False


def reclaim_worktree(config, session):
    """Return a warning when the original checkout needs to be retained."""
    path = Path(session["path"])
    expected = Path(config.workspace_root).resolve() / "headless-sessions" / session["id"]
    repo = Path(config.repo).expanduser().resolve()
    try:
        if (
            path.resolve() != expected
            or path.is_symlink()
            or path.parent.is_symlink()
            or expected.parent.is_symlink()
        ):
            return "Worktree retained because its path could not be verified."
        if not path.exists():
            return None
        if sys.platform == "linux" and _mount_within(
            expected, Path("/proc/self/mountinfo").read_bytes()
        ):
            return "Worktree retained because it contains a mount point."
        git_file = path / ".git"
        if not git_file.is_file() or git_file.is_symlink():
            return "Worktree retained because its Git registration could not be verified."
        top = Path(os.fsdecode(_git(path, "rev-parse", "--show-toplevel").rstrip(b"\n")))
        common_dir = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if (
            top.resolve() != expected
            or _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir") != common_dir
        ):
            return "Worktree retained because its Git registration could not be verified."
        git_dir = Path(os.fsdecode(_git(path, "rev-parse", "--absolute-git-dir").rstrip(b"\n")))
        registered = Path(os.fsdecode((git_dir / "gitdir").read_bytes().rstrip(b"\n")))
        worktrees = Path(os.fsdecode(common_dir.rstrip(b"\n"))).resolve() / "worktrees"
        if (
            git_dir.resolve().parent != worktrees
            or (git_dir / registered).resolve() != expected / ".git"
        ):
            return "Worktree retained because its Git registration could not be verified."
        # Git's non-force removal can delete ignored content on its own.
        index = _git(path, "ls-files", "-v", "-z").split(b"\0")
        if any(entry[:1] == b"S" or entry[:1].islower() for entry in index):
            return "Worktree retained because its Git index hides local changes."
        status = _git(
            path,
            "-c",
            "core.fsmonitor=false",
            "status",
            "--porcelain=v1",
            "-z",
            "--ignore-submodules=none",
            "--untracked-files=all",
            "--ignored=matching",
        )
        if _has_local_files(config, path, status, index):
            return "Worktree retained because it contains local changes or files."
        head = _git(path, "rev-parse", "--verify", "HEAD").decode().strip()
        _git(repo, "update-ref", f"refs/flotilla/archives/{session['id']}", head)
        _git(repo, "worktree", "remove", str(expected))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return "Worktree retained because Git cleanup could not be completed."
    return None
