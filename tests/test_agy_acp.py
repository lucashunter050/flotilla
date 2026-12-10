import json
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from slack_conductor.headless.agy_acp import AgyACP
from slack_conductor.headless.process_host import Rejected, launch, terminate

ACP_AGENT = """
import json, sys

def emit(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)

def update(sid, event, **fields):
    emit(method="session/update", params={
        "sessionId": sid, "update": {"sessionUpdate": event, **fields}
    })

first = None
first_correction = None
for line in sys.stdin:
    msg = json.loads(line)
    assert msg["jsonrpc"] == "2.0"
    method, args, rid = msg["method"], msg["params"], msg["id"]
    if method == "initialize":
        assert args["protocolVersion"] == 1
        emit(id=rid, result={"protocolVersion": 1})
    elif method == "session/resume":
        assert args["sessionId"] == "existing-native-id"
        assert args["mcpServers"] == []
        emit(id=rid, result={"sessionId": "existing-native-id"})
    elif method == "session/set_config_option":
        config_id, value = args["configId"], args["value"]
        assert (config_id, value) in {
            ("model", "gemini-4-neon-medium"), ("thought_level", "high")
        }
        emit(id=rid, result={"configOptions": [
            {"id": "model", "currentValue": "gemini-4-neon"},
            {"id": "thought_level", "currentValue": "high"},
        ]})
    elif method == "session/prompt":
        sid = args["sessionId"]
        prompt = args["prompt"][0]["text"]
        if prompt == "first":
            first = rid
            update(sid, "tool_call", kind="execute")
        elif prompt == "first correction":
            first_correction = rid
            emit(id=first, result={"stopReason": "end_turn"})
        elif prompt == "correction":
            assert first_correction is not None
            emit(id=first_correction, result={"stopReason": "end_turn"})
            update(sid, "agent_message_chunk", content={"type": "text", "text": "corrected"})
            emit(id=rid, result={"stopReason": "end_turn"})
        elif prompt == "waiting":
            update(sid, "agent_message_chunk", content={"type": "text", "text": "interim"})
            emit(id=rid, result={"stopReason": "cancelled"})
"""


@pytest.fixture
def channel(tmp_path):
    process = launch([sys.executable, "-u", "-c", ACP_AGENT], tmp_path, duplex=True)
    client = AgyACP(process)
    try:
        yield client
    finally:
        terminate(process)
        client.close()
        process.stdout.close()


def test_agy_acp_replaces_native_prompt_without_finishing_flotilla_turn(channel, tmp_path):
    sid = channel.start(
        tmp_path,
        {"model": "gemini-4-neon-medium", "effort": "high"},
        native_id="existing-native-id",
    )
    assert sid == "existing-native-id"
    lines = map(json.loads, channel.lines("first"))
    with ThreadPoolExecutor(max_workers=1) as reader:
        assert reader.submit(next, lines).result(timeout=5)["init"]["effort"] == "high"
        assert reader.submit(next, lines).result(timeout=5)["step_update"] == {
            "conversation_id": sid,
            "step_type": "user_input",
        }
        first_response = channel.steer_async(sid, None, "first correction", "first-steer")
        reader.submit(next, lines).result(timeout=5)
        assert reader.submit(next, lines).result(timeout=5)["event"] == "steer_ack"
        assert not first_response.done()
        with pytest.raises(Rejected, match="active turn"):
            channel.steer_async("other-native-id", None, "wrong session", "wrong-id")
        response = channel.steer_async(sid, None, "correction", "flotilla-message")
        events = reader.submit(list, lines).result(timeout=5)
    assert first_response.result(timeout=1)["stopReason"] == "end_turn"
    assert response.result(timeout=1)["stopReason"] == "end_turn"
    results = [row["result"] for row in events if row["event"] == "result"]
    assert results == [
        {"conversation_id": sid, "status": "SUCCESS", "response": "corrected", "error": None}
    ]
    assert any(row["event"] == "steer_ack" for row in events)
    with pytest.raises(Rejected, match="active turn"):
        channel.steer_async(sid, None, "late message", "late-id")


def test_agy_acp_never_reports_cancelled_partial_output_as_success(channel, tmp_path):
    sid = channel.start(tmp_path, {}, native_id="existing-native-id")
    with ThreadPoolExecutor(max_workers=1) as reader:
        events = reader.submit(list, map(json.loads, channel.lines("waiting"))).result(timeout=5)
    assert events[-1]["result"]["conversation_id"] == sid
    assert events[-1]["result"]["status"] == "ERROR"


def test_agy_workspace_write_requires_advertised_accept_edits(channel, tmp_path):
    with pytest.raises(RuntimeError, match="does not advertise accept-edits"):
        channel.start(tmp_path, {"permission_policy": "workspace-write"}, "existing-native-id")
