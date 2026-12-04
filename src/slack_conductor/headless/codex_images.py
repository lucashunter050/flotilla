"""Resolve completed Codex image generations into files for the Slack upload pipeline."""

import base64
import hashlib
import os
import tempfile
from pathlib import Path

from ..file_links import local_path, references
from ..uploads import MAX_BYTES


def _directory(thread_id):
    if (
        not isinstance(thread_id, str)
        or not thread_id
        or Path(thread_id).name != thread_id
        or thread_id in {".", ".."}
    ):
        return None
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    directory = home.resolve() / "generated_images" / thread_id
    if directory.resolve() != directory:
        return None
    return directory


def saved_image(item, thread_id):
    directory = _directory(thread_id)
    saved = item.get("savedPath")
    if directory and isinstance(saved, str) and saved:
        path = Path(saved)
        if path.parent == directory and not path.is_symlink() and path.is_file():
            return path

    return None


def generated_image(item, thread_id):
    saved = saved_image(item, thread_id)
    if saved is not None:
        return saved
    directory = _directory(thread_id)
    if directory is None:
        return None
    # Some app-server versions return only the base64 result.
    encoded = item.get("result")
    if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_BYTES + 2) // 3):
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    if len(data) > MAX_BYTES or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f"flotilla-{hashlib.sha256(data).hexdigest()}.png"
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
        try:
            f.write(data)
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)
    return path


def attach_images(text, paths, workspace):
    linked = set()
    for ref in references(text):
        if ref["image"]:
            try:
                linked.add(local_path(ref["href"], workspace))
            except (ValueError, OSError, RuntimeError):
                continue
    attachments = [
        f"![Generated image]({p.as_uri()})" for p in dict.fromkeys(paths) if p not in linked
    ]
    return "\n\n".join(filter(None, [text, *attachments]))
