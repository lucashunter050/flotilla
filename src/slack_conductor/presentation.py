"""Slack status replies have a live header; overflow replies contain only content."""

import html

from .file_links import image_blocks
from .markdown import BLOCK_BUDGET, markdown_chunks

STATES = {
    "creating": ("🏗️", "Creating workspace"),
    "starting": ("🚀", "Starting"),
    "thinking": ("🧠", "Thinking"),
    "working": ("⚙️", "Working"),
    "waiting": ("⏳", "Waiting"),
    "steering": ("↪️", "Steer sent"),
    "queued": ("🕓", "Queued"),
    "sending": ("📤", "Sending"),
    "done": ("✅", "Done"),
    "attention": ("🙋", "Needs attention"),
    "unconfirmed": ("⚠️", "Needs attention"),
    "failed": ("❌", "Failed"),
    "reconnecting": ("🔄", "Reconnecting"),
    "archiving": ("📦", "Archiving"),
    "archived": ("📦", "Archived"),
}


def _header(phase, detail):
    emoji, label = STATES[phase]
    detail = html.escape(" ".join(str(detail).split())[:120])
    return f"{emoji} *{label}*" + (f" · {detail}" if detail else "")


def pages(phase, content="", detail="", note=""):
    header = _header(phase, detail)
    body = content + (f"\n\nNote: {note}" if note else "")
    # Reserve room for the first page's header, including escaped characters.
    parts = markdown_chunks(body.strip(), limit=3900 - len(header) - 20) if body.strip() else [""]
    return [
        (header + (f"\n\n{part}" if part else "")) if i == 0 else part
        for i, part in enumerate(parts)
    ]


def render(phase, content="", detail="", note=""):
    return pages(phase, content, detail, note)[0]


def blocks(text, images=None, *, status_header=True):
    """Keep the status in Slack syntax; let Slack render the agent's Markdown."""
    output, body = [], text
    if status_header:
        header, _, body = text.partition("\n\n")
        output.append({"type": "section", "text": {"type": "mrkdwn", "text": header}})
    if body:
        output.extend(
            image_blocks(body, images) if images else [{"type": "markdown", "text": body}]
        )
    return output


def live(turn, note=""):
    phase, detail = turn.phase, turn.detail
    if turn.tasks:
        count = f"{len(turn.tasks)} background job" + ("s" if len(turn.tasks) != 1 else "")
        if turn.result_seq:
            phase = "waiting"
            detail = (
                next(iter(turn.tasks.values())) + " · " if len(turn.tasks) == 1 else ""
            ) + count
        else:
            detail = (detail + " · " if detail else "") + count
    header = _header(phase, detail)
    limit = 3900 - len(header) - 20
    note_body = f"Note: {note}" if note else ""
    body = (turn.content + "\n\n" + note_body).strip()
    parts = markdown_chunks(body, limit)
    first = next(parts, "")
    if next(parts, None) is None or not turn.content.strip():
        return header + (f"\n\n{first}" if first else "")

    omitted = "_Earlier output omitted from this preview._"
    # Keep room for both the output and the note, even when the note itself is long.
    note_budget = 4 if note_body else 0
    if note_body:
        note_body = next(markdown_chunks(note_body, 800, note_budget), "")
    preview_limit = limit - len(omitted) - len(note_body) - 4
    preview = next(
        markdown_chunks(
            turn.content.strip(), preview_limit, BLOCK_BUDGET - note_budget - 1, from_end=True
        ),
        "",
    )
    return "\n\n".join(part for part in (header, note_body, omitted, preview) if part)
