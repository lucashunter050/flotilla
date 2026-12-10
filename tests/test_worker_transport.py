"""Headless worker over the real loopback transport and server poller."""

import base64
import socket
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import pytest

from slack_conductor.config import Config
from slack_conductor.headless.disk import DISK_WAIT_DETAIL, DiskPressure, DiskReserve
from slack_conductor.headless.runtime import HeadlessRuntime
from slack_conductor.poller import Poller
from slack_conductor.remote import RemoteConductor
from slack_conductor.remote_client import Dispatcher, run_client
from slack_conductor.runtime_local import RuntimeProxy
from slack_conductor.slack_app import Bridge
from slack_conductor.store import Store
from tests.support import Slack

TOKEN = "worker-test-token-with-at-least-thirty-two-characters"


def eventually(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("headless transport did not reach the expected state")


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "README.md").write_text("test\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        ],
        check=True,
    )
    return repo


def _fake_engine(tmp_path):
    calls = tmp_path / "engine-calls.jsonl"
    binary = tmp_path / "claude"
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import json,os,sys,time\n"
        "from pathlib import Path\n"
        "args=sys.argv[1:]\n"
        "sid=args[args.index('--session-id')+1] if '--session-id' in args else args[args.index('--resume')+1]\n"
        "with open(os.environ['WORKER_ENGINE_CALLS'],'a') as f: f.write(json.dumps(args)+'\\n')\n"
        "assert args[args.index('--input-format')+1] == 'stream-json'\n"
        "assert '--replay-user-messages' in args\n"
        "user = json.loads(sys.stdin.readline())\n"
        "assert user['type'] == 'user' and user['message']['content']\n"
        "Path('artifact.txt').write_text('headless file bytes')\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':sid}),flush=True)\n"
        "print(json.dumps({**user,'session_id':sid,'isReplay':True}),flush=True)\n"
        "if '--resume' in args:\n"
        "    while not Path(os.environ['WORKER_ENGINE_RELEASE']).exists(): time.sleep(0.02)\n"
        "print(json.dumps({'type':'assistant','session_id':sid,'message':{'content':[{'type':'text','text':'headless answer'}]}}),flush=True)\n"
        "print(json.dumps({'type':'result','session_id':sid,'result':'headless answer'}),flush=True)\n"
    )
    binary.chmod(0o755)
    return binary, calls


def _event(ts, text, *, thread_ts=None):
    body = {
        "type": "app_mention",
        "channel": "C1",
        "ts": ts,
        "user": "U1",
        "text": text,
    }
    if thread_ts:
        body["thread_ts"] = thread_ts
    return {"team_id": "T1", "event": body}


def test_headless_worker_transports_queue_receipts_poller_files_and_reconnect(
    tmp_path, monkeypatch
):
    repo = _repo(tmp_path)
    binary, calls = _fake_engine(tmp_path)
    pressure = {"create": True, "launch": True}

    def require(self, *paths):
        if pressure["create"]:
            raise DiskPressure(DISK_WAIT_DETAIL)

    def require_launch(self, session):
        if pressure["launch"]:
            raise DiskPressure(DISK_WAIT_DETAIL)

    monkeypatch.setattr(DiskReserve, "require", require)
    monkeypatch.setattr(DiskReserve, "require_launch", require_launch)
    monkeypatch.setattr("slack_conductor.headless.execution.disk_retry_delay", lambda _: 1)
    monkeypatch.setattr("slack_conductor.slack_app.disk_retry_delay", lambda _: 1)
    monkeypatch.setenv("WORKER_ENGINE_CALLS", str(calls))
    release_engine = tmp_path / "release-engine"
    monkeypatch.setenv("WORKER_ENGINE_RELEASE", str(release_engine))
    server_state, client_state = tmp_path / "server", tmp_path / "client"
    server_state.mkdir()
    client_state.mkdir()
    server_config = Config(
        mode="server",
        state_dir=server_state,
        server_host="127.0.0.1",
        server_port=0,
        client_id="worker",
        send_mode="queue",
        model="",
        effort="",
    )
    server = RemoteConductor(server_config, TOKEN)
    server.start()
    port = server.server.socket.getsockname()[1]
    client_config = Config(
        mode="client",
        runtime_adapter="headless",
        state_dir=client_state,
        server_url=f"ws://127.0.0.1:{port}/client",
        client_id="worker",
        repo=repo,
        workspace_root=tmp_path / "workspaces",
        engine="claude",
        claude_binary=str(binary),
        engine_permission_policy="read-only",
        send_mode="queue",
    )
    store = Store(server_state / "bridge.sqlite")
    slack = Slack()
    slack.call = lambda *_args, **_kwargs: {"permalink": "https://slack.test/thread"}
    bridge = Bridge(server_config, store, server, slack, "B", "U1", "T1")
    stop = threading.Event()
    client = threading.Thread(target=run_client, args=(client_config, TOKEN, stop), daemon=True)
    client.start()
    try:
        eventually(server.ready)
        proxy = RuntimeProxy(client_state)
        assert proxy.probe()["adapter"] == "headless"
        first = _event("1", "<@B> [queue] first task")
        bridge.receive(first)
        bridge.receive(first)
        assert len(store.rows("SELECT * FROM events")) == 1

        def fail_status_edit(*args):
            raise RuntimeError("Slack status edit failed")

        with monkeypatch.context() as m:
            m.setattr(slack, "edit", fail_status_edit)
            with pytest.raises(RuntimeError, match="Slack status edit failed"):
                bridge.process(store.next_event())
        assert store.rows("SELECT state FROM events")[0]["state"] == "pending"
        eventually(store.next_event)
        bridge.process(store.next_event())
        event = store.rows("SELECT * FROM events")[0]
        assert event["state"] == "pending"
        assert event["retry_at"] > time.time()
        assert store.next_event() is None
        assert server.ready()
        assert not proxy.sessions()
        assert any(DISK_WAIT_DETAIL in text for _, text in slack.edits)
        with pytest.raises(DiskPressure):
            proxy.create("local-low-disk", {})

        pressure["create"] = False
        eventually(store.next_event)
        bridge.process(store.next_event())
        status = store.rows("SELECT * FROM statuses")[0]
        sid, wid = status["session_id"], status["workspace_id"]
        assert sid and wid and len(store.rows("SELECT * FROM statuses")) == 1
        eventually(
            lambda: server.db.receipt(sid, status["prompt"]).get("wait_reason") == "disk_pressure"
        )
        slack.edits.clear()
        bridge.poller.tick()
        assert any(DISK_WAIT_DETAIL in text for _, text in slack.edits)
        assert not calls.exists()
        assert server.ready()
        assert server.db.session(sid)["status"] == "idle"
        pressure["launch"] = False
        eventually(lambda: len(calls.read_text().splitlines()) == 1 if calls.exists() else False)
        eventually(lambda: proxy.observe(sid, view="snapshot")["rest"]["confirmed"])
        assert server.db.pickup(sid, status["prompt"])
        assert server.db.session(sid)["status"] == "idle"
        assert server.db.messages(sid, 0)[0]["event"]["kind"] == "input"
        bridge.poller.settle_seconds = 0
        eventually(lambda: _tick_complete(bridge.poller, store, status["id"]))
        assert store.status(status["id"])["result"] == "headless answer"
        assert any("headless answer" in text for _, text in slack.edits)

        # A resumed native session also waits, and a repeated submission is still idempotent.
        pressure["launch"] = True
        sent = proxy.submit(
            "repeat", sid, "m-repeat", "r-repeat", "follow-up", {"send_mode": "queue"}
        )
        assert (
            proxy.submit("repeat", sid, "m-repeat", "r-repeat", "follow-up", {"send_mode": "queue"})
            == sent
        )
        eventually(
            lambda: server.db.receipt(sid, "follow-up").get("wait_reason") == "disk_pressure"
        )
        assert len(calls.read_text().splitlines()) == 1
        pressure["launch"] = False
        eventually(lambda: server.db.pickup(sid, "follow-up"))
        assert len(calls.read_text().splitlines()) == 2

        # Drop the relay TCP connection while the native turn is still running.
        peer = server.peer
        peer.socket.shutdown(socket.SHUT_RDWR)
        eventually(lambda: server.ready() and server.peer is not peer)
        assert server.db.session(sid)["status"] == "working"
        assert server.db.pickup(sid, "follow-up")
        release_engine.touch()

        eventually(lambda: proxy.observe(sid, view="snapshot")["rest"]["confirmed"])
        events = [row["event"] for row in proxy.observe(sid, view="events")["events"]]
        assert sum(event["kind"] == "input" for event in events) == 2
        results = [event for event in events if event["kind"] == "result"]
        assert len(results) == 2
        assert results[-1]["text"] == "headless answer"
        assert not results[-1].get("error")

        workspace = Path(proxy.describe(sid)["path"])
        assert (workspace / "artifact.txt").read_bytes() == b"headless file bytes"
        key = "file-transfer"
        prepared = server.rpc(
            "files.prepare",
            {
                "key": key,
                "status": {"id": "reply", "event_key": key, "result": "[file](artifact.txt)"},
                "workspace_id": wid,
                "session_id": sid,
            },
            key=key,
        )
        item = prepared["files"][0]
        chunk = server.rpc(
            "files.chunk",
            {"key": key, "snapshot": item["remote_snapshot"], "offset": 0},
            key="file-chunk",
        )
        assert base64.b64decode(chunk["data"]) == b"headless file bytes"

        stop.set()
        client.join(timeout=5)
        assert not client.is_alive()
        restarted_stop = threading.Event()
        restarted = threading.Thread(
            target=run_client, args=(client_config, TOKEN, restarted_stop), daemon=True
        )
        restarted.start()
        try:
            eventually(server.ready)
            eventually(lambda: server.db.session(sid)["status"] == "idle")
            assert server.db.workspace(wid)["workspace_path"] == str(workspace)
            assert len(calls.read_text().splitlines()) == 2
        finally:
            restarted_stop.set()
            restarted.join(timeout=5)
            assert not restarted.is_alive()
    finally:
        stop.set()
        server.close()
        client.join(timeout=5)


def _tick_complete(poller: Poller, store: Store, status_id: int):
    poller.tick()
    return store.status(status_id)["state"] == "complete"


@pytest.mark.parametrize("stage", ["begin", "finish"])
def test_full_transport_receipt_retries_headless_create_without_duplicate(
    tmp_path, monkeypatch, stage
):
    config = Config(
        state_dir=tmp_path / "state",
        repo=_repo(tmp_path),
        workspace_root=tmp_path / "workspaces",
        claude_binary="true",
    )
    runtime = HeadlessRuntime(config)
    monkeypatch.setattr(runtime, "ready", lambda: True)
    dispatcher = Dispatcher(config, None, runtime)
    message = {
        "method": "runtime.create",
        "args": {"command_id": "request", "spec": {}},
        "key": "request",
    }
    original = getattr(dispatcher.receipts, stage)

    def full(*args):
        exc = sqlite3.OperationalError("database or disk is full")
        exc.sqlite_errorcode = sqlite3.SQLITE_FULL
        raise exc

    monkeypatch.setattr(dispatcher.receipts, stage, full)
    assert dispatcher.execute(message) == {"retry": True, "retry_reason": "disk_pressure"}
    assert len(runtime.sessions()) == (1 if stage == "finish" else 0)
    monkeypatch.setattr(dispatcher.receipts, stage, original)
    response = dispatcher.execute(message)
    assert len(runtime.sessions()) == 1
    assert response["value"]["session_id"] == runtime.sessions()[0]["session_id"]
    assert dispatcher.execute(message) == response
