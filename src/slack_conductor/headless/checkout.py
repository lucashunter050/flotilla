"""Create a session checkout without letting Git failures disconnect the worker."""

import errno
import hashlib
import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

from .disk import DISK_WAIT_DETAIL, DiskPressure

CHECKOUT_ERROR = (
    "Git could not create the session checkout. Check the worker repository and its hooks."
)
FETCH_ERROR = (
    "Git could not fetch the worktree base. Check the worker's Git remote and credentials."
)


def _git(repo, *args, error=CHECKOUT_ERROR, timeout=None, env=None):
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            check=True,
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C", **(env or {})},
        ).stdout
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            "Git timed out fetching the worktree base. Check the worker's connection and retry."
        ) from None
    except subprocess.CalledProcessError as exc:
        # stderr can contain private remote or hook output. Only expose known categories.
        detail = (exc.stderr or b"").lower()
        if b"no space left on device" in detail or b"disk quota exceeded" in detail:
            raise DiskPressure(DISK_WAIT_DETAIL) from None
        raise RuntimeError(error) from None


def _fetch_base(repo, base):
    remote, _, branch = base.partition("/")
    invalid_base = "worktree_base must name a remote branch such as origin/main."
    if not remote or not branch:
        raise ValueError(invalid_base)
    source = f"refs/heads/{branch}"
    base_key = hashlib.sha256(base.encode()).hexdigest()
    destination = f"refs/flotilla/bases/{base_key}"
    _git(repo, "check-ref-format", source, error=invalid_base)
    _git(
        repo,
        "remote",
        "get-url",
        "--",
        remote,
        error="The worktree_base remote is missing from the worker repository.",
    )
    # Keep the fetched tip separate from the operator's branches and FETCH_HEAD.
    _git(
        repo,
        "fetch",
        "--no-tags",
        "--no-prune",
        "--no-recurse-submodules",
        "--no-write-fetch-head",
        "--refmap=",
        "--",
        remote,
        f"+{source}:{destination}",
        error=FETCH_ERROR,
        timeout=25,
        env={"GIT_TERMINAL_PROMPT": "0"},
    )
    return _git(repo, "rev-parse", "--verify", f"{destination}^{{commit}}").decode().strip()


def git_common_dir(repo):
    return Path(
        os.fsdecode(
            _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(b"\n")
        )
    )


@contextmanager
def prepared_worktree(state_dir, repo, path, spec, *, worktree_base=""):
    # Git and SQLite cannot commit together. Keep proof of a successful Git
    # exit until the caller has committed the binding, including across restart.
    marker = state_dir / f"checkout-{path.name}.ready"
    request = json.dumps([str(repo), str(path), spec], sort_keys=True).encode()
    identity = hashlib.sha256(request).digest()
    if marker.exists():
        if (
            marker.read_bytes() != identity
            or path.is_symlink()
            or not path.is_dir()
            or git_common_dir(path) != git_common_dir(repo)
            or Path(os.fsdecode(_git(path, "rev-parse", "--show-toplevel").rstrip(b"\n")))
            != path.resolve()
        ):
            raise RuntimeError("Preserved headless checkout does not match its creation record")
    else:
        if path.exists() or path.is_symlink():
            raise RuntimeError("Workspace exists without a completed headless journal entry")
        # Reserve the receipt file before the large write. A failing hook may
        # leave files; never adopt or delete such a checkout on an ambiguous retry.
        pending = marker.with_suffix(".pending")
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with pending.open("wb") as receipt:
                receipt.write(identity)
                receipt.flush()
                os.fsync(receipt.fileno())
            revision = _fetch_base(repo, worktree_base) if worktree_base else "HEAD"
            _git(repo, "worktree", "add", "--detach", str(path), revision)
            pending.replace(marker)
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                raise DiskPressure(DISK_WAIT_DETAIL) from None
            raise
        finally:
            pending.unlink(missing_ok=True)
    yield
    marker.unlink(missing_ok=True)
