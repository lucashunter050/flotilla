import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest

from slack_conductor.headless.agy_acp import AgyACP
from slack_conductor.headless.agy_transcript import AgyTranscript
from slack_conductor.headless.process_host import launch, terminate


def transcript_path(home, sid):
    return home / ".gemini/antigravity-cli/brain" / sid / ".system_generated/logs/transcript.jsonl"


def record(prompt, **fields):
    return (
        json.dumps(
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "step_index": 10,
                "created_at": "2026-12-09T01:39:09Z",
                "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n"
                "The current local time is: 2026-12-09T01:39:09Z.\n</ADDITIONAL_METADATA>\n",
                **fields,
            }
        )
        + "\n"
    ).encode()


@pytest.fixture
def transcript(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    sid = str(uuid4())
    path = transcript_path(tmp_path, sid)
    path.parent.mkdir(parents=True)
    path.touch()
    observer = AgyTranscript(sid)
    try:
        yield observer, path
    finally:
        observer.close()


@pytest.mark.parametrize("trailing_content_newline", [True, False])
def test_only_new_complete_exact_user_rows_confirm_rapid_steers(
    transcript, trailing_content_newline
):
    observer, path = transcript
    path.write_bytes(record("same\nprompt") + b'{"partial":')
    observer.watch(1, "same\nprompt", observer.position())
    observer.watch(2, "same\nprompt", observer.position())
    observer.watch(3, "other", observer.position())
    with path.open("ab") as file:
        file.write(b"true}\n")
        file.write(record("same\nprompt", type="ASSISTANT"))
        file.write(record("same\nprompt", source="SYSTEM"))
        file.write(record("same\nprompt", status="ACTIVE"))
        file.write(record("same\nprompt plus suffix"))
        final_row = record("same\nprompt")
        if not trailing_content_newline:
            final_row = final_row.replace(b"</ADDITIONAL_METADATA>\\n", b"</ADDITIONAL_METADATA>")
        file.write(final_row[:-1])
        file.flush()
        assert observer.confirmations() == []
        file.write(b"\n" + record("same\nprompt") + record("other"))
    assert observer.confirmations() == [1, 2, 3]
    assert observer.confirmations() == []


def test_a_pre_submit_partial_row_cannot_confirm_a_steer(transcript):
    observer, path = transcript
    path.write_bytes(record("too early")[:-1])
    observer.watch(1, "too early", observer.position())
    with path.open("ab") as file:
        file.write(b"\n")
    assert observer.confirmations() == []


@pytest.mark.parametrize("rewrite", ["shorter", "regrown"])
def test_truncation_falls_back_to_rpc(transcript, rewrite):
    observer, path = transcript
    path.write_bytes(record("existing"))
    observer.watch(1, "new", observer.position())
    path.write_bytes(b"" if rewrite == "shorter" else record("changed") + record("new"))
    assert observer.confirmations() == []
    assert observer.position() is None


@pytest.mark.parametrize("link", ["file", "directory"])
def test_symlinks_are_ignored(transcript, tmp_path, link):
    observer, path = transcript
    if link == "file":
        target = tmp_path / "elsewhere.jsonl"
        path.rename(target)
        path.symlink_to(target)
    else:
        target = tmp_path / "elsewhere"
        path.parent.rename(target)
        path.parent.symlink_to(target, target_is_directory=True)
    assert observer.position() is None


def test_unsupported_identity_cannot_select_a_transcript(transcript):
    observer, _ = transcript
    invalid = AgyTranscript(f"../{observer.session_id}")
    assert invalid.position() is None


def test_oversized_row_disables_observation(transcript, monkeypatch):
    observer, path = transcript
    monkeypatch.setattr("slack_conductor.headless.agy_transcript.MAX_LINE", 400)
    observer.watch(1, "target", observer.position())
    path.write_bytes(b"x" * 401 + b"\n" + record("target"))
    assert observer.confirmations() == []
    assert observer.position() is None


def test_rpc_fallback_retires_identical_watches_and_skips_unrelated_backlog(transcript):
    observer, path = transcript
    observer.watch(1, "repeat", observer.position())
    observer.watch(2, "repeat", observer.position())
    observer.forget(1)
    assert not observer.watches
    with path.open("ab") as file:
        file.write(record("repeat") + (b"unrelated\n" * 20_000))
    observer.watch(3, "repeat", observer.position())
    observer.watch(4, "fresh", observer.position())
    with path.open("ab") as file:
        file.write(record("repeat") + record("fresh"))
    assert observer.confirmations() == [4]


def test_transcript_pickup_precedes_rpc_and_survives_disconnect(tmp_path, transcript):
    observer, path = transcript
    fake = """
import json, sys

def emit(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)

for line in sys.stdin:
    msg = json.loads(line)
    rid, method = msg["id"], msg["method"]
    if method == "initialize":
        emit(id=rid, result={"protocolVersion": 1})
    elif method == "session/resume":
        emit(id=rid, result={"sessionId": sys.argv[1]})
    elif method == "session/prompt" and msg["params"]["prompt"][0]["text"] == "initial":
        emit(method="session/update", params={
            "sessionId": sys.argv[1],
            "update": {"sessionUpdate": "agent_thought_chunk"}
        })
"""
    process = launch([sys.executable, "-c", fake, observer.session_id], tmp_path, duplex=True)
    client = AgyACP(process)
    reader = ThreadPoolExecutor(max_workers=1)
    try:
        sid = client.start(tmp_path, {}, native_id=observer.session_id)
        events = map(json.loads, client.lines("initial"))
        assert reader.submit(next, events).result(timeout=3)["event"] == "init"
        assert (
            reader.submit(next, events).result(timeout=3)["step_update"]["step_type"]
            == "user_input"
        )
        next_event = reader.submit(next, events)
        confirmed = client.steer_async(sid, None, "first correction", "confirmed")
        unconfirmed = client.steer_async(sid, None, "missing", "unconfirmed")
        assert not confirmed.done()
        with path.open("ab") as file:
            file.write(record("first correction"))
        assert next_event.result(timeout=3)["event"] == "steer_ack"
        assert confirmed.result(timeout=0) is None
        assert not unconfirmed.done()
        terminate(process)
        with pytest.raises(RuntimeError, match="disconnected"):
            reader.submit(next, events).result(timeout=3)
        assert confirmed.result(timeout=0) is None
        with pytest.raises(RuntimeError, match="disconnected"):
            unconfirmed.result(timeout=0)
    finally:
        terminate(process)
        reader.shutdown()
        client.close()
        process.stdout.close()


def test_missing_baseline_cannot_confirm_an_identical_later_steer(transcript):
    observer, path = transcript
    path.unlink()
    initial_position = observer.position()
    assert initial_position is None
    observer.watch(1, "repeat", initial_position)
    path.touch()
    observer.watch(2, "repeat", observer.position())
    observer.watch(3, "fresh", observer.position())
    path.write_bytes(record("repeat") + record("fresh"))
    assert observer.confirmations() == [3]
