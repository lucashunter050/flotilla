"""Read-only observation of Antigravity's native conversation transcript."""

import json
import os
import re
import stat
import uuid
from pathlib import Path

CHUNK = 64 * 1024
MAX_LINE = 2_000_000
MAX_STEERS = 64
START = "<USER_REQUEST>\n"
END = "\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: "
METADATA = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\.\n</ADDITIONAL_METADATA>\n?")


def _user_prompt(line):
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(row, dict)
        or row.get("type") != "USER_INPUT"
        or row.get("source") != "USER_EXPLICIT"
        or row.get("status") != "DONE"
        or type(row.get("step_index")) is not int
        or not isinstance(row.get("created_at"), str)
    ):
        return None
    content = row.get("content")
    if not isinstance(content, str) or not content.startswith(START):
        return None
    prompt, marker, metadata = content[len(START) :].rpartition(END)
    if marker and METADATA.fullmatch(metadata):
        return prompt
    return None


def _open_transcript(session_id):
    try:
        if str(uuid.UUID(session_id)) != session_id:
            return None
        directory = os.open(Path.home(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in (
                ".gemini",
                "antigravity-cli",
                "brain",
                session_id,
                ".system_generated",
                "logs",
            ):
                child = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
                os.close(directory)
                directory = child
            fd = os.open(
                "transcript.jsonl", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory
            )
        finally:
            os.close(directory)
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                return fd
        except OSError:
            os.close(fd)
            raise
        os.close(fd)
    except (OSError, ValueError):
        pass
    return None


class AgyTranscript:
    def __init__(self, session_id):
        self.session_id = session_id
        self.fd = None
        self.disabled = False
        self.offset = 0
        self.line_start = 0
        self.anchor = (0, b"")
        self.high_water = 0
        self.partial = bytearray()
        self.skip_partial = False
        self.watches = []
        self.unconfirmed = set()

    def close(self):
        self.disabled = True
        self.watches.clear()
        self.partial.clear()
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _size(self):
        size = os.fstat(self.fd).st_size
        anchor_at, anchor = self.anchor
        if size < self.high_water or os.pread(self.fd, len(anchor), anchor_at) != anchor:
            raise OSError("Antigravity transcript was rewritten")
        anchor_at = max(0, size - 64)
        anchor = os.pread(self.fd, size - anchor_at, anchor_at)
        if len(anchor) != size - anchor_at:
            raise OSError("Antigravity transcript was truncated")
        self.high_water = size
        self.anchor = (anchor_at, anchor)
        return size

    def position(self):
        """Capture the file offset before writing a native prompt request."""
        if self.disabled:
            return None
        try:
            if self.fd is None:
                self.fd = _open_transcript(self.session_id)
                if self.fd is None:
                    return None
            size = self._size()
            if not self.watches:
                self.offset = self.line_start = size
                self.partial.clear()
                self.skip_partial = bool(size and not self.anchor[1].endswith(b"\n"))
            return size
        except OSError:
            self.close()
            return None

    def watch(self, request_id, prompt, position):
        if self.disabled or prompt in self.unconfirmed:
            return
        if len(self.watches) + len(self.unconfirmed) >= MAX_STEERS:
            self.close()
        elif position is None:
            self._forget_prompt(prompt)
        else:
            self.watches.append((request_id, prompt, position))

    def _forget_prompt(self, prompt):
        self.unconfirmed.add(prompt)
        self.watches = [watch for watch in self.watches if watch[1] != prompt]

    def forget(self, request_id):
        for watched, prompt, _ in self.watches:
            if watched == request_id:
                # A delayed transcript row for this RPC could look like
                # confirmation for an identical later prompt.
                self._forget_prompt(prompt)
                break

    def confirmations(self):
        if not self.watches:
            return []
        try:
            size = self._size()
            data = os.pread(self.fd, min(CHUNK, size - self.offset), self.offset)
        except OSError:
            self.close()
            return []
        confirmations = []
        segments = data.split(b"\n")
        for index, chunk in enumerate(segments):
            self.offset += len(chunk)
            if not self.skip_partial:
                self.partial.extend(chunk)
                if len(self.partial) > MAX_LINE:
                    self.close()
                    return confirmations
            if index == len(segments) - 1:
                break
            if not self.skip_partial and (prompt := _user_prompt(self.partial)) is not None:
                for watch_index, (request_id, requested, earliest) in enumerate(self.watches):
                    if self.line_start >= earliest and prompt == requested:
                        confirmations.append(request_id)
                        self.watches.pop(watch_index)
                        break
            self.partial.clear()
            self.skip_partial = False
            self.offset += 1
            self.line_start = self.offset
        return confirmations
