"""Hand an explicit Slack request off to a dedicated work channel."""

import hashlib
import html
import re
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


def channel_api(slack, method, *, ignore_error=None, **payload):
    try:
        with retry_slack_transport():
            return slack.call(method, **payload)
    except SlackApiError as exc:
        reason = exc.response.get("error")
        if ignore_error and reason == ignore_error:
            return None
        if reason == "missing_scope":
            raise ValueError(
                "Ask the Flotilla Slack app operator to reinstall the app with "
                "`channels:read`, `channels:manage`, `groups:read`, and `groups:write`."
            ) from None
        raise ValueError(f"Slack could not complete the work channel request ({reason}).") from None


def matching_channel(channel, private):
    return channel.get("is_private") is private and not any(
        channel.get(flag) for flag in ("is_ext_shared", "is_pending_ext_shared", "is_ext_ws_shared")
    )


def find_created_channel(bridge, name, private):
    # Create has no retry token. Reuse an exact name only if our own bot created it.
    cursor = ""
    while True:
        page = channel_api(
            bridge.slack,
            "conversations_list",
            types="private_channel" if private else "public_channel",
            team_id=bridge.team_id,
            limit=200,
            cursor=cursor or None,
        )
        for channel in page["channels"]:
            if channel["name"] != name:
                continue
            if (
                channel.get("creator") == bridge.bot_id
                and not channel.get("is_archived")
                and matching_channel(channel, private)
            ):
                return channel["id"]
            raise ValueError("The work channel name is already in use. Send a new [code] handoff.")
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            raise ValueError(
                "Slack did not return the existing work channel. Send a new [code] handoff."
            )


def create_work_channel(bridge, brief, key, private):
    slug = re.sub(r"[^a-z0-9]+", "-", brief.lower()).strip("-")[:48].rstrip("-") or "work"
    suffix = hashlib.sha256(key.encode()).hexdigest()[:12]
    name = f"flotilla-{slug}-{suffix}"
    result = channel_api(
        bridge.slack,
        "conversations_create",
        ignore_error="name_taken",
        name=name,
        is_private=private,
        team_id=bridge.team_id,
    )
    if result is None:
        return find_created_channel(bridge, name, private)
    created = result["channel"]
    if not matching_channel(created, private):
        raise ValueError("Slack returned a work channel with unexpected privacy.")
    return created["id"]


def start_code_channel(bridge, store, event, text, key, client_id):
    source = event["channel"]
    if source.startswith("D") or event.get("channel_type") in {"im", "mpim"}:
        raise ValueError("Use [code] in a Slack channel or a thread in that channel.")
    if store.code_channel_root(bridge.team_id, source) is not None:
        raise ValueError("This is already a Flotilla work channel.")
    route = {"owner_id": event["user"], "client_id": client_id}
    if route["owner_id"] != bridge.owner_id:
        raise ValueError("Use one of your own Flotilla profiles to start a code channel.")
    brief, _, command = parse(text, bridge.bot_id, bridge.config)
    if not brief or command:
        raise ValueError("Include a task after [code], without another session command.")

    saved = store.code_channel_handoff(key)
    if saved and saved["source_notified"]:
        return

    slack = bridge.slack
    root = event.get("thread_ts") or event["ts"]
    kickoff = saved["thread_ts"] if saved else ""
    if not kickoff:
        origin = channel_api(slack, "conversations_info", channel=source)["channel"]
        private = origin.get("is_private")
        if not isinstance(private, bool) or origin.get("is_im") or origin.get("is_mpim"):
            raise ValueError("Flotilla could not verify the source channel's privacy.")
        if not matching_channel(origin, private):
            raise ValueError("Start [code] from a channel in your own Slack workspace.")
        if saved:
            channel = saved["channel"]
            destination = channel_api(slack, "conversations_info", channel=channel)["channel"]
            if not matching_channel(destination, private):
                raise ValueError("The work channel's privacy no longer matches the source.")
        else:
            channel = create_work_channel(bridge, brief, key, private)
            store.reserve_code_channel(bridge.team_id, channel, key)
        kickoff = start_channel_session(
            bridge, store, event, text, brief, key, route, channel, root
        )
    else:
        channel = saved["channel"]
    with retry_slack_transport():
        link = slack.call("chat_getPermalink", channel=channel, message_ts=kickoff)["permalink"]
        slack.post(
            source,
            root,
            f"[Continue in the Flotilla work channel]({link})",
            f"code-source:{key}",
            status_header=False,
        )
    store.mark_code_channel_notified(key)


def start_channel_session(bridge, store, event, text, brief, key, route, channel, root):
    slack = bridge.slack
    channel_api(
        slack,
        "conversations_invite",
        ignore_error="already_in_channel",
        channel=channel,
        users=event["user"],
    )
    with retry_slack_transport():
        link = slack.call("chat_getPermalink", channel=event["channel"], message_ts=root)[
            "permalink"
        ]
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
    return kickoff


def archive_code_channel(slack, channel):
    channel_api(slack, "conversations_archive", ignore_error="already_archived", channel=channel)
