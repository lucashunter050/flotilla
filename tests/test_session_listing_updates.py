from unittest.mock import Mock

from slack_conductor.slack_routing import Routing
from slack_conductor.slack_sessions import listing_targets, refresh_listing, thread_url
from tests.test_slack_routing import event, setup


def test_old_listing_tracks_replies_and_repairs_deleted_anchor(tmp_path):
    bridge, _ = setup(tmp_path)
    router = Routing(bridge)
    channel, root = "C1", "1.000001"
    targets = {(channel, root): "2.000002"}
    original = thread_url(bridge.slack.workspace_url, channel, root, "2.000002")
    text = f"**mac** · `opus` · idle · [Open thread]({original})\nSee also {original}."
    router.dm_command = Mock(return_value=text)
    router.receive(event("U1", "5.000001", "sessions", direct=True))

    links = router.session_links
    bridge.slack.call = Mock(return_value={"messages": [{"ts": root, "latest_reply": "2.000002"}]})
    bridge.slack.edit_listing = Mock()
    pending = links.next_pending()
    assert pending.targets == targets
    refresh_listing(router, pending)
    refresh_listing(router, links.next_pending())
    bridge.slack.edit_listing.assert_not_called()

    links.observe(channel, root, "7.000000")
    refresh_listing(router, links.next_pending())
    dm, ts, updated = bridge.slack.edit_listing.call_args.args
    assert (dm, ts) == ("D1", "1")
    assert listing_targets(updated, bridge.slack.workspace_url) == {(channel, root): "7.000000"}
    assert updated.endswith(f"See also {original}.")

    links.observe(channel, None, "7.000000", deleted=True)
    refresh_listing(router, links.next_pending())
    refresh_listing(router, links.next_pending())
    bridge.slack.edit_listing.assert_called_with(dm, ts, text)
    assert links.next_pending() is None
