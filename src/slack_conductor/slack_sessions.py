"""Render owned Slack thread bindings against each client's current session inventory."""

import html
import logging
import re

from slack_sdk.errors import SlackApiError, SlackClientError


def session_rows(bridge, bindings, inventory):
    live = (
        {}
        if inventory is None
        else {(item["session_id"], item["workspace_id"]): item for item in inventory}
    )
    for row in bindings:
        model = row["model"]
        status = row["status"]
        if inventory is None:
            if not row["unfinished"]:
                continue
            status = f"offline · last known {status}"
        else:
            item = live.get((row["session_id"], row["workspace_id"]))
            if item is None or item["state"] == "archived":
                continue
            config = item.get("configuration") or {}
            model = (
                (config.get("effective") or {}).get("model")
                or config.get("model")
                or (config.get("requested") or {}).get("model")
                or model
            )
            activity = item.get("activity")
            if activity in {"needs_user_input", "needs_user_permission", "needs_plan_response"}:
                status = "needs attention"
            elif activity in {"working", "running"}:
                status = "running"
            elif activity and (
                activity != "idle"
                or status not in {"queued", "starting", "delivering", "failed", "attention"}
            ):
                status = activity.replace("_", " ")
        if not model and row["event_key"]:
            # Older headless bindings stored the original client default only in the create receipt.
            receipts = getattr(bridge.conductor, "receipts", None)
            receipt = receipts and receipts.saved("runtime:create:" + row["event_key"])
            if receipt:
                created = receipt[1].get("value") or {}
                if created.get("session_id") == row["session_id"]:
                    model = created.get("spec", {}).get("model")
        yield row | {"model": model or "profile default", "status": status}


def thread_url(workspace_url, channel, root, anchor):
    return f"{workspace_url}/archives/{channel}/p{anchor.replace('.', '')}?thread_ts={root}&cid={channel}"


def latest_reply(slack, channel, root):
    page = slack.call(
        "conversations_replies", channel=channel, ts=root, limit=1, retry_rate_limit=False
    )
    for message in page.get("messages", ()):
        if message.get("ts") == root:
            return message.get("latest_reply") or root
    return None


# Prompt previews are escaped, single-line text. Only generated row headers own links.
ROW_LINK = re.compile(
    r"(?m)^\*\*[^\n*]+\*\* · `[^`\n]+` · [^\n]+? · \[Open thread\]\("
    r"(?P<workspace>https://[^/\s)]+)/archives/(?P<channel>[A-Z0-9]+)/p(?P<anchor>\d{7,})"
    r"\?thread_ts=(?P<root>\d+\.\d{6})&cid=(?P=channel)\)$"
)


def listing_targets(text, workspace_url):
    targets = {}
    for match in ROW_LINK.finditer(text):
        if match["workspace"] == workspace_url:
            anchor = match["anchor"]
            targets[match["channel"], match["root"]] = f"{anchor[:-6]}.{anchor[-6:]}"
    return targets


def refresh_listing(router, pending):
    if pending.needs_resolution:

        def lookup(source, root):
            try:
                return latest_reply(router.slack, source, root)
            except SlackApiError as exc:
                if exc.response.get("error") not in {
                    "thread_not_found",
                    "message_not_found",
                    "channel_not_found",
                    "not_in_channel",
                }:
                    raise
                return None

        for key in sorted(pending.needs_resolution):
            router.session_links.resolve_thread(key, lookup)
        # Re-read the durable targets before editing. A Slack event may have raced the lookup.
        return

    targets = pending.targets

    def update(match):
        anchor = targets.get((match["channel"], match["root"]))
        if not anchor or match["workspace"] != router.slack.workspace_url:
            return match[0]
        start, end = match.span("anchor")
        return (
            match.string[match.start() : start]
            + anchor.replace(".", "")
            + match.string[end : match.end()]
        )

    text = ROW_LINK.sub(update, pending.text)
    if text != pending.text:
        try:
            router.slack.edit_listing(pending.channel, pending.ts, text)
        except SlackApiError as exc:
            if exc.response.get("error") not in {
                "message_not_found",
                "channel_not_found",
                "cant_update_message",
            }:
                raise
            router.session_links.forget(pending.channel, pending.ts)
            return
    router.session_links.acknowledge(pending, text, targets)


def run_link_updates(router, stop):
    log = logging.getLogger(__name__)
    while not stop.is_set():
        delay = 1
        pending = None
        try:
            pending = router.session_links.next_pending()
            if pending:
                refresh_listing(router, pending)
        except Exception as exc:  # noqa: BLE001 - keep independent listings moving after failures
            log.warning("Session listing refresh failed (%s)", type(exc).__name__)
            if isinstance(exc, SlackApiError) and exc.response.status_code == 429:
                delay = max(1, int(exc.response.headers.get("Retry-After", 60)))
            if pending:
                router.session_links.retry(pending, max(15, delay))
        stop.wait(delay)


def session_listing(router, user):
    entries = []
    unavailable = []
    read_replies = True
    for client_id, profile, _ in router.user_profiles(user):
        bridge = router.to_bridge(client_id)
        bindings = router.store.list_sessions(router.team_id, user, client_id, bridge.store)
        if not bindings:
            continue
        inventory = getattr(bridge.conductor, "session_inventory", lambda: None)()
        if inventory is None:
            unavailable.append(profile)
        for row in session_rows(bridge, bindings, inventory):
            channel, ts = row["channel"], row["thread_ts"]
            reply_ts = row["reply_ts"] or ts
            if read_replies:
                try:
                    reply_ts = latest_reply(router.slack, channel, ts) or reply_ts
                except SlackApiError as exc:
                    if exc.response.status_code == 429:
                        read_replies = False
                except (OSError, SlackClientError):
                    pass
            url = thread_url(router.slack.workspace_url, channel, ts, reply_ts)
            preview = " ".join(row["prompt"].split())
            if len(preview) > 240:
                preview = preview[:239].rstrip() + "…"
            preview = re.sub(r"([\\`*_\[\]])", r"\\\1", html.escape(preview, quote=False))
            model = html.escape(row["model"], quote=False)
            line = f"**{profile}** · `{model}` · {row['status']} · [Open thread]({url})"
            entries.append(
                (row["updated_at"], f"{line}\n{preview or 'Opening message unavailable.'}")
            )
    paragraphs = [entry for _, entry in sorted(entries, reverse=True)]
    if unavailable:
        profiles = ", ".join(f"`{profile}`" for profile in unavailable)
        paragraphs.append(
            f"Couldn’t verify open sessions on {profiles}. "
            "Only unfinished Slack work is shown for unavailable profiles."
        )
    return "\n\n".join(paragraphs) or "You have no active Slack sessions."
