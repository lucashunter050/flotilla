from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from slack_conductor.slack_app import (
    BoltSocketModeHandler,
    SocketModeHandler,
    observe_session_reply,
)


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (
            {"type": "message", "subtype": "bot_message", "thread_ts": "10", "ts": "11"},
            (("C1", "10", "11"), {}),
        ),
        (
            {"type": "message", "thread_ts": "10", "ts": "11"},
            (("C1", "10", "11"), {}),
        ),
        (
            {"type": "app_mention", "thread_ts": "10", "ts": "11"},
            (("C1", "10", "11"), {}),
        ),
        (
            {
                "type": "message",
                "subtype": "message_changed",
                "hidden": True,
                "message": {"ts": "11"},
                "previous_message": {"thread_ts": "10"},
                "ts": "20",
                "event_ts": "20",
            },
            (("C1", "10", "11"), {}),
        ),
        (
            {
                "type": "message",
                "subtype": "message_deleted",
                "hidden": True,
                "previous_message": {"thread_ts": "10"},
                "deleted_ts": "11",
                "ts": "20",
            },
            (("C1", "10", "11"), {"deleted": True}),
        ),
        (
            {"type": "message", "subtype": "message_deleted", "deleted_ts": "11"},
            (("C1", None, "11"), {"deleted": True}),
        ),
        ({"type": "message", "thread_ts": "10", "ts": "10"}, None),
        ({"type": "message", "subtype": "message_replied", "thread_ts": "10", "ts": "11"}, None),
        ({"type": "reaction_added", "thread_ts": "10", "ts": "11"}, None),
    ],
)
def test_observe_session_reply(event, expected):
    links = Mock()
    observe_session_reply({"team_id": "T2", "event": {"channel": "C1", **event}}, "T1", links)
    links.observe.assert_not_called()

    observe_session_reply({"team_id": "T1", "event": {"channel": "C1", **event}}, "T1", links)
    if expected is None:
        links.observe.assert_not_called()
    else:
        args, kwargs = expected
        links.observe.assert_called_once_with(*args, **kwargs)


def test_bot_reply_is_observed_before_bolt_can_discard_it(monkeypatch):
    links = Mock()
    bolt = Mock()
    monkeypatch.setattr(BoltSocketModeHandler, "handle", bolt)
    handler = SocketModeHandler.__new__(SocketModeHandler)
    handler.observe_event = lambda body: observe_session_reply(body, "T1", links)
    request = SimpleNamespace(
        type="events_api",
        payload={
            "team_id": "T1",
            "event": {
                "type": "message",
                "subtype": "bot_message",
                "channel": "C1",
                "thread_ts": "10",
                "ts": "11",
            },
        },
    )

    def check_observation(*_):
        links.observe.assert_called_once_with("C1", "10", "11")

    bolt.side_effect = check_observation
    handler.handle(None, request)
    bolt.assert_called_once_with(None, request)
