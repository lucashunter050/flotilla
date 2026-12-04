import logging
import time
import uuid

from slack_sdk.errors import SlackApiError

from .presentation import blocks

log = logging.getLogger(__name__)


class SlackIO:
    def __init__(self, client, *, workspace_url=""):
        self.client = client
        self.workspace_url = workspace_url.rstrip("/")

    def call(self, method, *, retry_rate_limit=True, **kwargs):
        for attempt in range(5):
            try:
                return getattr(self.client, method)(**kwargs)
            except SlackApiError as exc:
                if not retry_rate_limit or exc.response.status_code != 429 or attempt == 4:
                    raise
                time.sleep(max(1, int(exc.response.headers.get("Retry-After", "1"))))

    def post(self, channel, thread_ts, text, key, *, images=None, status_header=True):
        return self._message(
            "chat_postMessage",
            channel=channel,
            thread_ts=thread_ts,
            text=text,
            blocks=blocks(text, images, status_header=status_header),
            client_msg_id=str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
            unfurl_links=False,
            unfurl_media=False,
        )["ts"]

    def edit_listing(self, channel, ts, text):
        self._message(
            "chat_update",
            channel=channel,
            ts=ts,
            text=text,
            blocks=blocks(text, status_header=False),
            retry_rate_limit=False,
        )

    def edit(self, status, text, *, images=None, file_ids=None):
        self._message(
            "chat_update",
            channel=status["channel"],
            ts=status["status_ts"],
            text=text,
            blocks=blocks(text, images),
            **({"file_ids": file_ids} if file_ids else {}),
        )

    def _message(self, method, **kwargs):
        try:
            return self.call(method, **kwargs)
        except SlackApiError as exc:
            error = exc.response.get("error")
            if error == "msg_too_long" and kwargs.get("blocks") and kwargs.get("text"):
                # Slack can build the screen-reader fallback from the full block content.
                del kwargs["text"]
                return self.call(method, **kwargs)
            if error != "invalid_blocks":
                raise
            # Markdown expands server-side and can exceed Slack's 50-block limit.
            # The rejected write had no effect; deliver all text and clear stale blocks.
            log.warning("Slack rejected Markdown blocks; delivering text fallback")
            delivered = self.call(method, **(kwargs | {"blocks": []}))
            if kwargs.get("file_ids") and any(b.get("slack_file") for b in kwargs["blocks"]):
                # The fallback shares private files with the thread. Slack can
                # now resolve the image blocks on this same status message.
                try:
                    return self.call(method, **kwargs)
                except SlackApiError as retry:
                    if retry.response.get("error") not in {"invalid_blocks", "msg_too_long"}:
                        raise
            return delivered

    def delete(self, status):
        try:
            self.call("chat_delete", channel=status["channel"], ts=status["status_ts"])
        except SlackApiError as exc:
            if exc.response.get("error") != "message_not_found":
                raise
