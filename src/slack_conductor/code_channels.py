"""Hand an explicit Slack request off to a native code channel."""

import html
import re
import uuid
from contextlib import contextmanager

from slack_sdk.errors import SlackApiError, SlackClientError

from .conductor.journal import Unconfirmed
from .protocol import parse


def handoff_text(text, bot_id):
    match = re.match(rf"^\s*<@{re.escape(bot_id)}>\s*\[(?i:code)\]\s*", text)
    return text[match.end() :] if match else None


def discussion_context(slack, event, root):
    if root == event["ts"]:
        return ""
    try:
        page = slack.call(
            "conversations_replies",
            channel=event["channel"],
            ts=root,
            latest=event["ts"],
            limit=15,
            retry_rate_limit=False,
        )
    except (OSError, SlackClientError):
        return ""
    messages = [
        f"{message['user']}: {message['text'][:1000]}"
        for message in page.get("messages", ())
        if message.get("user")
        and message.get("text")
        and not message.get("bot_id")
        and not message.get("hidden")
        and message.get("subtype") in (None, "file_share")
        and message.get("ts") != event["ts"]
    ]
    return "\n".join(messages)[:6000]


@contextmanager
def retry_slack_transport():
    try:
        yield
    except SlackApiError as exc:
        if getattr(exc.response, "status_code", 0) >= 500 or exc.response.get("error") in {
            "ratelimited",
            "request_timeout",
        }:
            raise Unconfirmed("Slack Code request is pending") from exc
        raise
    except (OSError, SlackClientError) as exc:
        raise Unconfirmed("Slack Code request is pending") from exc


def code_api(slack, method, **payload):
    try:
        with retry_slack_transport():
            return slack.call("api_call", api_method=method, json=payload)
    except SlackApiError as exc:
        reason = exc.response.get("error")
        if method == "agents.conversations.archive" and reason == "already_archived":
            return None
        if reason in {"missing_scope", "feature_disabled", "not_allowed_token_type"}:
            raise ValueError(
                "Ask the Flotilla Slack app operator to enable code channels and grant "
                "`code_channels:manage`."
            ) from None
        raise ValueError(f"Slack could not complete the code channel request ({reason}).") from None


def start_code_channel(bridge, store, event, text, key, client_id):
    source = event["channel"]
    if source.startswith("D") or event.get("channel_type") in {"im", "mpim"}:
        raise ValueError("Use [code] in a Slack channel or a thread in that channel.")
    if store.code_channel_root(bridge.team_id, source) is not None:
        raise ValueError("This is already a Flotilla code channel.")
    route = {"owner_id": event["user"], "client_id": client_id}
    if route["owner_id"] != bridge.owner_id:
        raise ValueError("Use one of your own Flotilla profiles to start a code channel.")
    brief, _, command = parse(text, bridge.bot_id, bridge.config)
    if not brief or command:
        raise ValueError("Include a task after [code], without another session command.")

    slack = bridge.slack
    root = event.get("thread_ts") or event["ts"]
    with retry_slack_transport():
        link = slack.call("chat_getPermalink", channel=source, message_ts=root)["permalink"]
    result = code_api(
        slack,
        "agents.conversations.create",
        session_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"flotilla:code:{key}")),
        origin_channel_id=source,
        origin_message_ts=event["ts"],
    )
    channel = result["channel_id"]
    if store.reserve_code_channel(bridge.team_id, channel):
        return

    context = discussion_context(slack, event, root)
    excerpt = "\n\nEarlier discussion (context only):\n" + context if context else ""
    with retry_slack_transport():
        kickoff = slack.post(
            channel,
            None,
            f"**Coding session**\n\n{html.escape(brief[:1000], quote=False)}\n\n"
            f"[Original discussion]({link}) · Mention <@{bridge.bot_id}> here to steer the session.",
            f"code-kickoff:{key}",
            status_header=False,
        )
    # Queue as the requester so the existing session ownership and engine rules apply.
    destination = {
        "type": "app_mention",
        "channel": channel,
        "ts": kickoff,
        "user": event["user"],
        "text": f"<@{bridge.bot_id}> {text}",
        "flotilla_context": (
            f"\n\nOriginal Slack discussion: {link}\n"
            "Use the discussion to resolve references in the dispatch request."
            f"{excerpt}"
        ),
    }
    store.accept_routed(bridge.team_id, destination, route, bridge.store, code_channel=True)


def archive_code_channel(slack, channel):
    code_api(slack, "agents.conversations.archive", channel_id=channel)
