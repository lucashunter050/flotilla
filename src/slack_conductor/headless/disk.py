"""Filesystem admission for headless worktree creation and engine launches."""

import errno
import logging
import os
import sqlite3
from pathlib import Path

from ..conductor.journal import Unconfirmed

log = logging.getLogger(__name__)

DISK_WAIT_REASON = "disk_pressure"
DISK_WAIT_DETAIL = "waiting for disk space on the worker"


class DiskPressure(Unconfirmed):
    """The operation can be retried using its original command identity."""


def is_disk_full(exc):
    if isinstance(exc, OSError):
        return exc.errno in {errno.ENOSPC, errno.EDQUOT}
    return getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_FULL


def disk_retry_delay(previous):
    return min(60, max(5, previous * 2))


class DiskReserve:
    def __init__(self, config):
        self.state_dir = Path(config.state_dir)
        self.bytes = getattr(config, "headless_reserve_bytes", 1024**3)
        self.inodes = getattr(config, "headless_reserve_inodes", 4096)

    def require(self, *paths):
        if not (self.bytes or self.inodes):
            return
        for candidate in (self.state_dir, *paths):
            path = Path(candidate).expanduser().resolve()
            while not path.exists() and path != path.parent:
                path = path.parent
            stats = os.statvfs(path)
            available_bytes = stats.f_bavail * stats.f_frsize
            # Some filesystems do not report a finite inode pool.
            available_inodes = stats.f_favail
            if available_bytes < self.bytes or (
                stats.f_files > 0 and 0 <= available_inodes < self.inodes
            ):
                log.debug(
                    "Headless disk reserve at %s: %s bytes and %s inodes available",
                    path,
                    available_bytes,
                    available_inodes,
                )
                raise DiskPressure(DISK_WAIT_DETAIL)

    def require_launch(self, session):
        worktree = Path(session["path"])
        if session["engine"] == "claude":
            engine_home = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
        elif session["engine"] == "agy":
            engine_home = Path.home() / ".gemini" / "antigravity-cli"
        else:
            engine_home = os.environ.get("CODEX_HOME") or Path.home() / ".codex"
        tmp = os.environ.get("TMPDIR") or "/tmp"
        self.require(worktree, worktree / engine_home, worktree / tmp)
