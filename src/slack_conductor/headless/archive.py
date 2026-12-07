"""Reclaim archived checkouts and regenerable caches while preserving local work."""

import os
import re
import shutil
import subprocess
import sys
from contextlib import ExitStack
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


def _cache_is_safe(path, root):
    candidate = path / root
    if not candidate.is_dir() or any(
        (path / parent).is_symlink() for parent in (root, *root.parents)
    ):
        return False
    for parent in root.parents:
        if parent == Path("."):
            break
        directory = path / parent
        if os.path.lexists(directory / ".git") or all(
            os.path.lexists(directory / marker) for marker in ("HEAD", "objects", "refs")
        ):
            return False
    for directory, directories, files in os.walk(candidate, onerror=_raise_walk_error):
        names = {name.casefold() for name in (*directories, *files)}
        if ".git" in names or {"head", "objects", "refs"} <= names:
            return False
        if sys.platform != "linux" and os.path.ismount(directory):
            return False
    return True


def _remove_cache(path, root, *, identity=None):
    # Keep the deletion anchored to real directories even if an ancestor is renamed.
    with ExitStack() as stack:
        directory = None
        for part_index, part in enumerate((*path.parts, *root.parts[:-1])):
            directory = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            stack.callback(os.close, directory)
            if (
                identity is not None
                and part_index == len(path.parts) - 1
                and not os.path.samestat(os.fstat(directory), identity)
            ):
                raise OSError("Worktree changed during archive cleanup")
        shutil.rmtree(root.name, dir_fd=directory)


def _cleanup_candidates(config, path, status, index):
    caches = set(getattr(config, "archive_cache_dirs", ()))
    cache_roots = set()
    ignored = set()
    local = set()
    entries = status.rstrip(b"\0").split(b"\0") if status else ()
    for entry in entries:
        relative = Path(os.fsdecode(entry[3:]))
        if not entry.startswith(b"!! "):
            local.add(relative)
            continue
        if relative == Path(".env") and _provisioned_env(config, path / relative):
            continue
        ignored.add(relative)
        candidates = list(relative.parents)
        if entry.endswith(b"/"):
            candidates.append(relative)
        cache_roots.update(parent for parent in candidates if parent.name in caches)
    safe = set()
    if cache_roots:
        # The index omits staged deletions. A replacement at such a path can be ignored.
        committed = _git(path, "ls-tree", "-r", "-z", "--name-only", "HEAD").split(b"\0")
        indexed = [entry[2:] for entry in index]
        protected = local | {Path(os.fsdecode(entry)) for entry in committed + indexed if entry}
        # Compare case-insensitively to account for Git's spelling on macOS volumes.
        protected = {Path(str(relative).casefold()) for relative in protected}
        ancestors = {parent for relative in protected for parent in relative.parents}
        for root in sorted(cache_roots, key=lambda relative: (len(relative.parts), relative)):
            folded = Path(str(root).casefold())
            if folded in ancestors or any(
                parent in protected for parent in (folded, *folded.parents)
            ):
                continue
            if any(parent in safe for parent in root.parents):
                continue
            if _cache_is_safe(path, root):
                safe.add(root)
    retain = bool(local) or any(
        not any(parent in safe for parent in (relative, *relative.parents)) for relative in ignored
    )
    return retain, safe


def _registered_git_dir(repo, expected):
    git_file = expected / ".git"
    if not git_file.is_file() or git_file.is_symlink():
        return None
    top = Path(os.fsdecode(_git(expected, "rev-parse", "--show-toplevel").rstrip(b"\n")))
    common_dir = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if (
        top.resolve() != expected
        or _git(expected, "rev-parse", "--path-format=absolute", "--git-common-dir") != common_dir
    ):
        return None
    git_dir = Path(os.fsdecode(_git(expected, "rev-parse", "--absolute-git-dir").rstrip(b"\n")))
    registered = Path(os.fsdecode((git_dir / "gitdir").read_bytes().rstrip(b"\n")))
    worktrees = Path(os.fsdecode(common_dir.rstrip(b"\n"))).resolve() / "worktrees"
    if (
        git_dir.resolve().parent != worktrees
        or (git_dir / registered).resolve() != expected / ".git"
    ):
        return None
    return git_dir


def _inspect_checkout(config, path):
    index = _git(path, "ls-files", "-v", "-z").split(b"\0")
    if any(entry[:1] == b"S" or entry[:1].islower() for entry in index):
        return None
    status = _git(
        path,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain=v1",
        "-z",
        "--no-renames",
        "--ignore-submodules=none",
        "--untracked-files=all",
        "--ignored=matching",
    )
    return _cleanup_candidates(config, path, status, index)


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
        if _registered_git_dir(repo, expected) is None:
            return "Worktree retained because its Git registration could not be verified."
        # Git's non-force removal can delete ignored content on its own.
        cleanup = _inspect_checkout(config, path)
        if cleanup is None:
            return "Worktree retained because its Git index hides local changes."
        retain, caches = cleanup
        if retain:
            warning = "Worktree retained because it contains local changes or files."
            removed = 0
            failed = False
            for root in sorted(caches):
                try:
                    _remove_cache(expected, root)
                except OSError:
                    failed = True
                else:
                    removed += 1
            if removed:
                noun = "directory" if removed == 1 else "directories"
                warning += f" Removed {removed} regenerable cache {noun}."
            if failed:
                warning += " Some cache directories could not be fully removed."
            return warning
        head = _git(path, "rev-parse", "--verify", "HEAD").decode().strip()
        _git(repo, "update-ref", f"refs/flotilla/archives/{session['id']}", head)
        _git(repo, "worktree", "remove", str(expected))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return "Worktree retained because Git cleanup could not be completed."
    return None
