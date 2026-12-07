"""Reclaim caches from retained Claude agent worktrees on an opted-in worker."""

import json
import logging
import os
import re
import stat
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from .archive import _inspect_checkout, _mount_within, _registered_git_dir, _remove_cache

log = logging.getLogger(__name__)
_AGENT = re.compile(r"agent-([a-f0-9]{16,32})\.meta\.json")
_NATIVE = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
_PROC = Path("/proc")


def project_directory(path):
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return config / "projects" / re.sub(r"[^a-zA-Z0-9-]", "-", str(path))


def _open_record(path):
    if path.resolve() != path:
        raise ValueError("Claude history path contains a symlink")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    record = os.fdopen(fd, encoding="utf-8")
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        record.close()
        raise ValueError("Claude history is not a regular file")
    return record


def _launches(project, native_id, parent_path, agents):
    """Match Claude's structured Agent tool results to the parent session."""
    found = defaultdict(set)
    with _open_record(project / f"{native_id}.jsonl") as history:
        for line in history:
            if '"toolUseResult"' not in line:
                continue
            row = json.loads(line)
            if (
                row.get("type") != "user"
                or row.get("sessionId") != native_id
                or row.get("cwd") != str(parent_path)
                or row.get("isSidechain") is not False
            ):
                continue
            result = row.get("toolUseResult")
            if not isinstance(result, dict):
                continue
            agent = result.get("agentId")
            if not isinstance(agent, str) or agent not in agents:
                continue
            blocks = row.get("message", {}).get("content", [])
            if isinstance(blocks, list):
                for block in blocks:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        tool_use_id = block.get("tool_use_id")
                        if isinstance(tool_use_id, str):
                            found[agent].add(tool_use_id)
    return found


def _child_timestamp(transcript, native_id, agent, path):
    with _open_record(transcript) as child:
        row = json.loads(child.readline())
    if (
        row.get("sessionId") == native_id
        and row.get("agentId") == agent
        and row.get("cwd") == str(path)
        and row.get("isSidechain") is True
    ):
        timestamp = datetime.fromisoformat(row["timestamp"])
        if timestamp.tzinfo is not None:
            return int(timestamp.timestamp())
    return None


def _original_registration(git_dir, started):
    # A replacement registration begins after the first child record.
    # An expired or rewritten initial entry also leaves ownership unverified.
    with _open_record(git_dir / "logs/HEAD") as reflog:
        initial = reflog.readline()
    match = re.fullmatch(r"0{40,64} [0-9a-f]+ .+> (\d+) [+-]\d{4}\s*", initial)
    return match is not None and int(match[1]) <= started + 1


def _process_uses(path):
    """Look for worker-user processes using the checkout without signalling them."""
    prefix = os.fsencode(path) + b"/"
    root = prefix[:-1]

    def within(entry):
        entry = entry.removesuffix(b" (deleted)")
        return entry == root or entry.startswith(prefix)

    for process in _PROC.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            links = [process / "cwd", process / "exe", *(process / "fd").iterdir()]
            for link in links:
                try:
                    if within(os.readlink(os.fsencode(link))):
                        return True
                except FileNotFoundError:
                    continue
            with (process / "maps").open("rb") as maps:
                if any(within(line.split(maxsplit=5)[-1].rstrip(b"\n")) for line in maps):
                    return True
        except (FileNotFoundError, ProcessLookupError):
            continue
    return False


def _docker_uses(path):
    """Check bind sources that worker-user /proc entries may not expose."""
    sockets = {Path("/var/run/docker.sock"), Path(f"/run/user/{os.getuid()}/docker.sock")}
    host = os.environ.get("DOCKER_HOST", "")
    if host.startswith("unix:///"):
        sockets.add(Path(host.removeprefix("unix://")))
    local_sockets = set()
    for socket in sockets:
        try:
            socket.stat()
        except FileNotFoundError:
            continue
        local_sockets.add(socket.resolve())
    for socket in sorted(local_sockets):
        docker = ["docker", f"--host=unix://{socket}"]
        active = subprocess.check_output(
            [*docker, "ps", "--quiet", "--no-trunc"], timeout=5, text=True
        ).split()
        if not active:
            continue
        if not all(re.fullmatch(r"[0-9a-f]{64}", container) for container in active):
            raise ValueError("Invalid Docker container list")
        containers = json.loads(
            subprocess.check_output([*docker, "inspect", "--type=container", *active], timeout=5)
        )
        if len(containers) != len(active):
            raise ValueError("Incomplete Docker container list")
        for container in containers:
            for mount in container["Mounts"]:
                if mount["Type"] == "bind":
                    source = Path(mount["Source"]).resolve()
                    if source.is_relative_to(path) or path.is_relative_to(source):
                        return True
    return False


def _owned_caches(config, session, repo, project, agent, metadata, tool_use_ids):
    path = repo / ".claude" / "worktrees" / f"agent-{agent}"
    with _open_record(metadata) as record:
        meta = json.load(record)
    if (
        meta.get("spawnedWithWorktree") is not True
        or meta.get("finished") is not True
        or meta.get("worktreePath") != str(path)
        or meta.get("worktreeBranch") != f"worktree-agent-{agent}"
        or meta.get("toolUseId") not in tool_use_ids
        or path.resolve(strict=True) != path
    ):
        return 0
    if any(
        evidence != metadata for evidence in project.parent.glob(f"*/*/subagents/{metadata.name}")
    ):
        return 0
    transcript = metadata.with_name(f"agent-{agent}.jsonl")
    started = _child_timestamp(transcript, session["native_id"], agent, path)
    if started is None:
        return 0
    identity = path.stat()
    git_dir = _registered_git_dir(repo, path)
    if (
        git_dir is None
        or not _original_registration(git_dir, started)
        or _mount_within(path, (_PROC / "self/mountinfo").read_bytes())
    ):
        return 0
    cleanup = _inspect_checkout(config, path)
    if cleanup is None:
        return 0
    removed = 0
    for root in sorted(cleanup[1]):
        if _process_uses(path) or _docker_uses(path):
            break
        _remove_cache(path, root, identity=identity)
        removed += 1
    return removed


def reclaim_claude_subagent_caches(config, session):
    if (
        not getattr(config, "archive_claude_subagent_caches", False)
        or not config.archive_cache_dirs
        or session["engine"] != "claude"
        or not _NATIVE.fullmatch(session["native_id"] or "")
        or sys.platform != "linux"
    ):
        return None
    parent_path = Path(session["path"])
    expected = Path(config.workspace_root).resolve() / "headless-sessions" / session["id"]
    project = project_directory(parent_path)
    directory = project / session["native_id"] / "subagents"
    try:
        if parent_path != expected or parent_path.resolve() != expected:
            return None
        if not directory.is_dir() or directory.resolve() != directory:
            return None
        agents = {
            match[1]: path for path in directory.iterdir() if (match := _AGENT.fullmatch(path.name))
        }
        if not agents:
            return None
        launches = _launches(project, session["native_id"], parent_path, agents)
        repo = Path(config.repo).resolve()
    except (OSError, RuntimeError, ValueError, AttributeError, TypeError):
        log.debug("Could not verify Claude subagent history", exc_info=True)
        return None
    removed = 0
    for agent, tool_use_ids in launches.items():
        try:
            removed += _owned_caches(
                config, session, repo, project, agent, agents[agent], tool_use_ids
            )
        except (
            OSError,
            RuntimeError,
            ValueError,
            AttributeError,
            TypeError,
            KeyError,
            subprocess.SubprocessError,
        ):
            log.debug("Could not reclaim caches in Claude agent %s", agent, exc_info=True)
    if removed:
        noun = "directory" if removed == 1 else "directories"
        return f"Removed {removed} regenerable cache {noun} from Claude subagent worktrees."
    return None
