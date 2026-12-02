import pytest

from slack_conductor.session_links import SessionLinks

THREAD = ("source", "100.000001")
OTHER = ("source", "101.000001")
FIRST = "110.000001"
SECOND = "110.000002"
THIRD = "110.000003"


def test_only_indexed_pages_follow_newer_replies(tmp_path):
    path = tmp_path / "links.db"
    links = SessionLinks(path)
    links.remember("dm1", FIRST, "original one", {THREAD: FIRST})
    links.remember("dm2", FIRST, "original two", {THREAD: FIRST})
    links.remember("dm1", SECOND, "unrelated", {OTHER: FIRST})

    assert not links.observe(*OTHER, FIRST)
    assert not links.observe("unindexed", THREAD[1], THIRD)
    assert not links.observe(*THREAD, THREAD[1])
    assert links.next_pending() is None
    assert links.observe(*THREAD, THIRD)
    assert not links.observe(*THREAD, SECOND)

    links = SessionLinks(path)
    for channel in ("dm1", "dm2"):
        pending = links.next_pending()
        assert pending.channel == channel
        assert pending.previous_targets == {THREAD: FIRST}
        assert pending.targets == {THREAD: THIRD}
        assert not pending.needs_resolution
        assert links.acknowledge(pending, "updated", pending.targets)
    assert links.next_pending() is None


def test_replacement_edit_ack_preserves_new_events(tmp_path):
    links = SessionLinks(tmp_path / "links.db")
    links.remember("dm", FIRST, "original", {THREAD: FIRST, OTHER: FIRST})
    links.observe(*THREAD, SECOND)
    first = links.next_pending()

    links.observe(*THREAD, THIRD)
    links.observe(*OTHER, SECOND)
    assert links.acknowledge(first, "first edit", first.targets)
    pending = links.next_pending()
    assert pending.text == "first edit"
    assert pending.previous_targets == {THREAD: SECOND, OTHER: FIRST}
    assert pending.targets == {THREAD: THIRD, OTHER: SECOND}
    assert not links.acknowledge(first, "obsolete edit", first.targets)
    assert links.acknowledge(pending, "second edit", pending.targets)
    assert links.next_pending() is None


def test_deletion_can_invalidate_a_replacement_during_resolution(tmp_path):
    links = SessionLinks(tmp_path / "links.db")
    links.remember("dm", FIRST, "original", {THREAD: FIRST, OTHER: FIRST})
    assert not links.observe("source", None, THIRD, deleted=True)
    assert links.observe("source", None, FIRST, deleted=True)
    first = links.next_pending()
    assert first.needs_resolution == {THREAD, OTHER}

    # Slack can return a replacement whose deletion arrives before the edit commits.
    assert links.observe(*THREAD, SECOND, deleted=True)
    assert links.acknowledge(first, "first edit", {THREAD: SECOND, OTHER: OTHER[1]})
    pending = links.next_pending()
    assert pending.needs_resolution == {THREAD}
    assert pending.previous_targets == {THREAD: SECOND, OTHER: OTHER[1]}
    assert links.acknowledge(pending, "second edit", {THREAD: THREAD[1], OTHER: OTHER[1]})
    assert links.next_pending() is None
    assert links.observe(*THREAD, THIRD)


def test_retry_reconciliation_and_forget_survive_restart(tmp_path, monkeypatch):
    path = tmp_path / "links.db"
    links = SessionLinks(path)
    links.remember("dm", FIRST, "original", {THREAD: FIRST})
    links.remember("dm", SECOND, "another page", {OTHER: FIRST})
    links.reconcile("dm", FIRST)
    pending = links.next_pending()
    assert pending.needs_resolution == {THREAD}
    now = 100
    monkeypatch.setattr("slack_conductor.session_links.time.time", lambda: now)
    links.retry(pending, 10)

    links = SessionLinks(path)
    assert links.next_pending() is None
    now = 110
    assert links.next_pending() == pending
    links.forget("dm", FIRST)
    assert not links.acknowledge(pending, "deleted listing", pending.targets)
    assert not links.observe(*THREAD, SECOND)
    assert links.next_pending() is None
    links.reconcile()
    assert links.next_pending().needs_resolution == {OTHER}


def test_resolution_survives_later_lookup_failure_and_deduplicates_pages(tmp_path):
    path = tmp_path / "links.db"
    links = SessionLinks(path)
    links.remember("dm1", FIRST, "one", {THREAD: FIRST, OTHER: FIRST})
    links.remember("dm2", FIRST, "two", {THREAD: FIRST})
    links.reconcile()
    calls = []

    def lookup(channel, root):
        key = (channel, root)
        calls.append(key)
        if key == OTHER:
            raise RuntimeError("Retry later")
        return SECOND

    links.resolve_thread(THREAD, lookup)
    with pytest.raises(RuntimeError, match="Retry later"):
        links.resolve_thread(OTHER, lookup)

    links = SessionLinks(path)
    links.resolve_thread(THREAD, lookup)
    assert calls == [THREAD, OTHER]
    pending = links.next_pending()
    assert pending.targets == {THREAD: SECOND, OTHER: FIRST}
    assert pending.needs_resolution == {OTHER}
    links.resolve_thread(OTHER, lambda *_: None)
    pending = links.next_pending()
    assert pending.targets[OTHER] == FIRST
    assert not pending.needs_resolution
    assert links.acknowledge(pending, "updated one", pending.targets)
    pending = links.next_pending()
    assert pending.channel == "dm2"
    assert pending.targets == {THREAD: SECOND}
    assert not pending.needs_resolution


def test_resolution_preserves_deletion_during_lookup(tmp_path):
    links = SessionLinks(tmp_path / "links.db")
    links.remember("dm", FIRST, "original", {THREAD: FIRST})
    links.observe(*THREAD, FIRST, deleted=True)

    def lookup(channel, root):
        assert links.observe(channel, root, SECOND, deleted=True)
        return SECOND

    links.resolve_thread(THREAD, lookup)
    pending = links.next_pending()
    assert pending.targets == {THREAD: FIRST}
    assert pending.needs_resolution == {THREAD}
    links.resolve_thread(THREAD, lambda *_: THREAD[1])
    pending = links.next_pending()
    assert pending.targets == {THREAD: THREAD[1]}
    assert not pending.needs_resolution


def test_frequently_updated_page_does_not_block_waiting_page(tmp_path):
    links = SessionLinks(tmp_path / "links.db")
    links.remember("dm1", FIRST, "one", {THREAD: FIRST})
    links.remember("dm2", FIRST, "two", {THREAD: FIRST})
    links.observe(*THREAD, SECOND)
    pending = links.next_pending()
    assert pending.channel == "dm1"
    links.observe(*THREAD, THIRD)
    links.acknowledge(pending, "updated one", pending.targets)
    assert links.next_pending().channel == "dm2"
