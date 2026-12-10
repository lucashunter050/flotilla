"""Headless runtime contract with disposable repos and fake engine executables."""

import json
import os
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from slack_conductor.headless.process_host import launch, terminate
from slack_conductor.headless.runtime import HeadlessRuntime
from slack_conductor.headless.store import Store
from slack_conductor.runtime import Unsupported

ENGINE_SCRIPT = """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
engine = Path(sys.argv[0]).name
with open(os.environ['HEADLESS_CALLS'], 'a') as calls:
    calls.write(json.dumps({'engine':engine,'args':args,'cwd':os.getcwd()})+'\\n')
if 'slow' in args:
    time.sleep(10)
if engine == 'claude':
    identity = args[args.index('--session-id')+1] if '--session-id' in args else args[args.index('--resume')+1]
    first_input = json.loads(sys.stdin.readline())
    prompt = first_input['message']['content']

    def replay(message):
        print(json.dumps({**message, 'isReplay': True, 'session_id': identity}), flush=True)

    if prompt == 'resume-with-stopped-job':
        assert '--resume' in args
        for event in (
            {'type':'system','subtype':'task_notification','task_id':'old-job','status':'stopped'},
            {'type':'system','subtype':'init'},
            {'type':'result','subtype':'success','is_error':False,'origin':{'kind':'task-notification'},
             'result':''},
        ):
            print(json.dumps({**event, 'session_id':identity}), flush=True)
    print(json.dumps({'type':'system','subtype':'init','session_id':identity}), flush=True)
    if prompt == 'no-ack':
        sys.exit(1)
    replay(first_input)
    if prompt == 'stale-job':
        print(json.dumps({'type': 'system', 'subtype': 'task_notification', 'status': 'completed',
            'session_id': identity, 'task_id': 'job'}), flush=True)
    if prompt in {'background', 'background-early', 'background-exit', 'background-folded'}:
        task = {'type': 'system', 'session_id': identity, 'task_id': 'job'}
        print(json.dumps({**task, 'subtype': 'task_started'}), flush=True)
        if prompt in {'background-early', 'background-folded'}:
            print(json.dumps({**task, 'subtype': 'task_notification', 'status': 'completed'}), flush=True)
        if prompt == 'background-folded':
            print(json.dumps({'type': 'result', 'session_id': identity, 'result': 'Combined answer'}), flush=True)
            assert sys.stdin.readline() == ''
            sys.exit(0)
        print(json.dumps({'type': 'result', 'session_id': identity, 'result': 'Waiting'}), flush=True)
        if prompt == 'background-exit':
            sys.exit(0)
        if prompt == 'background':
            print(json.dumps({**task, 'subtype': 'task_notification', 'status': 'running'}), flush=True)
            correction = json.loads(sys.stdin.readline())
            print(json.dumps({**task, 'subtype': 'task_notification', 'status': 'completed'}), flush=True)
            replay(correction)
        assert sys.stdin.readline() == ''
        release = Path(os.environ['HEADLESS_CALLS'] + '.release')
        while not release.exists():
            time.sleep(0.02)
        print(json.dumps({'type':'system','subtype':'init','session_id':identity}), flush=True)
    if prompt in {'background-live-child', 'background-live-child-lost', 'background-no-callback'}:
        def system(subtype, **fields):
            print(json.dumps({'type': 'system', 'session_id': identity,
                              'subtype': subtype, **fields}), flush=True)
        child = {'task_id': 'child', 'task_type': 'local_bash', 'parent_task_id': 'agent'}
        system('task_started', task_id='agent')
        system('background_tasks_changed', tasks=[{'task_id': 'agent'}, child])
        print(json.dumps({'type': 'result', 'session_id': identity, 'result': 'Waiting'}), flush=True)
        system('task_notification', task_id='agent', status='completed')
        system('background_tasks_changed', tasks=[child])
        system('task_started', task_id='waiter')
        system('task_notification', task_id='waiter', status='completed')
        if prompt == 'background-live-child-lost':
            sys.exit(0)
        release = Path(os.environ['HEADLESS_CALLS'] + '.release')
        while not release.exists():
            time.sleep(0.02)
        # stdin must still be open while the child is live.
        import select
        assert not select.select([sys.stdin], [], [], 0)[0]
        system('background_tasks_changed', tasks=[{'task_id': 'watcher', 'ambient': True}])
        if prompt == 'background-no-callback':
            assert sys.stdin.readline() == ''
            sys.exit(0)
        system('status', status='requesting')
        time.sleep(0.2)
        assert not select.select([sys.stdin], [], [], 0)[0]
        print(json.dumps({'type': 'result', 'session_id': identity, 'result': 'Child callback'}), flush=True)
        assert sys.stdin.readline() == ''
        sys.exit(0)
    if prompt == 'background-overlap':
        task = {'type': 'system', 'session_id': identity}
        def system(subtype, **fields):
            print(json.dumps({**task, 'subtype': subtype, **fields}), flush=True)
        system('task_started', task_id='first-job')
        system('task_started', task_id='second-job')
        system('task_notification', task_id='first-job', status='completed')
        print(json.dumps({'type': 'result', 'session_id': identity, 'result': 'Waiting'}), flush=True)
        system('init')
        system('task_notification', task_id='second-job', status='completed')
        print(json.dumps({'type': 'result', 'session_id': identity, 'result': 'First callback'}), flush=True)
        release = Path(os.environ['HEADLESS_CALLS'] + '.release')
        while not release.exists():
            time.sleep(0.02)
        system('init')
    if prompt == 'slow':
        time.sleep(10)
    output = 'claude answer'
    if prompt in {'steer-me', 'finish-before-replay'}:
        correction = json.loads(sys.stdin.readline())
        release = Path(os.environ['HEADLESS_CALLS'] + '.release')
        while not release.exists():
            time.sleep(0.02)
    if prompt == 'steer-me':
        if isinstance(correction['message']['content'], list):
            output = correction['message']['content'][0]['text']
        else:
            output = correction['message']['content']
        replay(correction)
    print(json.dumps({'type':'assistant','session_id':identity,'message':{'content':[{'type':'text','text':output}]}}), flush=True)
    if prompt != 'no-result':
        print(json.dumps({'type':'result','session_id':identity,'result':output}), flush=True)
    if prompt == 'finish-before-replay':
        replay(correction)
else:
    identity = '22222222-2222-4222-8222-222222222222'
    turn = {'id': 'native-turn', 'status': 'inProgress'}

    def send(**data):
        print(json.dumps(data), flush=True)

    def done(text='codex answer'):
        send(method='item/completed', params={'threadId': identity, 'turnId': turn['id'],
            'item': {'type': 'agentMessage', 'text': text}})
        send(method='turn/completed', params={'threadId': identity,
            'turn': {**turn, 'status': 'completed'}})

    for line in sys.stdin:
        request = json.loads(line)
        method = request['method']
        if method == 'initialized':
            continue
        req_id = request['id']
        params = request['params']
        if method == 'initialize':
            send(id=req_id, result={})
        elif method == 'model/list':
            send(id=req_id, result={'data': [{'model': 'discovered-codex', 'isDefault': True}]})
        elif method in {'thread/start', 'thread/resume'}:
            assert params['approvalPolicy'] == 'never' and params['sandbox'] == 'read-only'
            with open(os.environ['HEADLESS_CALLS'] + '.threads', 'a') as threads:
                threads.write(json.dumps([method, params]) + '\\n')
            send(id=req_id, result={'thread': {'id': identity}, 'model': params['model']})
        elif method == 'turn/start':
            assert params['threadId'] == identity
            send(id=req_id, result={'turn': turn})
            prompt = params['input'][0]['text']
            if prompt == 'generate images':
                import base64
                data = b'\\x89PNG\\r\\n\\x1a\\n' + bytes(1_550_000)
                folder = Path(os.environ['CODEX_HOME']) / 'generated_images' / identity
                folder.mkdir(parents=True)
                saved = folder / 'the cover.png'
                saved.write_bytes(data)
                item = {'type': 'imageGeneration', 'status': 'completed',
                        'savedPath': str(saved), 'result': base64.b64encode(data).decode()}
                for who in ('other', turn['id'], turn['id']):
                    send(method='item/completed', params={'threadId': identity, 'turnId': who,
                         'item': item if who == turn['id'] else dict(item, savedPath='/other.png')})
                send(method='item/completed', params={'threadId': identity, 'turnId': turn['id'],
                     'item': {'type': 'imageGeneration', 'status': 'completed',
                              'result': base64.b64encode(data[:15]).decode()}})
                done('')
            elif prompt not in {'steer-me', 'reject-steer', 'disconnect-steer'}:
                done()
        elif method == 'turn/steer':
            assert params['threadId'] == identity and params['expectedTurnId'] == turn['id']
            if prompt == 'disconnect-steer':
                sys.exit(0)
            if prompt == 'reject-steer':
                send(id=req_id, error={'code': -32600, 'message': 'no active turn'})
                done()
            else:
                send(id=req_id, result={'turnId': turn['id']})
                done(params['input'][0]['text'])

"""


def _fixture(tmp_path, engine="claude"):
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
    for name in ("claude", "codex"):
        binary = tmp_path / name
        binary.write_text(ENGINE_SCRIPT)
        binary.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    return SimpleNamespace(
        state_dir=tmp_path / "state",
        repo=repo,
        workspace_root=tmp_path / "workspaces",
        engine=engine,
        claude_binary=tmp_path / "claude",
        codex_binary=tmp_path / "codex",
        engine_model="fallback-model",
        engine_effort="medium",
        engine_permission_policy="read-only",
    ), calls


def _wait(predicate, timeout=5):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("headless worker did not reach expected state")


def test_codex_large_image_only_turn_reaches_file_delivery(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path, "codex")
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    runtime = HeadlessRuntime(config)
    created = runtime.create("image-create", {"engine": "codex"})
    sid = created["session_id"]
    runtime.submit("send", sid, "user-message", "run", "generate images", {})
    runtime.start({sid: sid})
    try:
        _wait(
            lambda: any(row["event"]["kind"] == "result" for row in runtime.observe(sid)["events"])
        )
        _wait(lambda: runtime.observe(sid, view="snapshot")["rest"]["confirmed"])
        events = [row["event"] for row in runtime.observe(sid)["events"]]
        result = next(e["text"] for e in events if e["kind"] == "result")
        assert "the%20cover.png" in result
        assert len(json.dumps(events)) < 8_000
        plan = runtime.files(
            "files.prepare",
            {
                "key": "reply",
                "workspace_id": created["workspace_id"],
                "session_id": sid,
                "status": {"id": 1, "event_key": "reply", "result": result},
            },
        )
        assert len(plan["refs"]) == len(plan["files"]) == 2
        assert all(f["image"] and not f["error"] for f in plan["files"])
        assert sorted(f["length"] for f in plan["files"]) == [15, 1_550_008]
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_create_queue_resume_and_archive(tmp_path, monkeypatch, engine):
    config, calls = _fixture(tmp_path, engine)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    spec = {"repo": str(config.repo), "engine": engine, "model": "chosen", "effort": "high"}
    created = runtime.create("create-1", spec)
    sid = created["session_id"]
    assert runtime.create("create-1", spec) == created
    assert Path(runtime.describe(sid)["path"]).is_dir()
    assert runtime.ready() is False
    assert not calls.exists()
    first = runtime.submit("send-1", sid, "m1", "r1", "first", {"send_mode": "queue"})
    second = runtime.submit("send-2", sid, "m2", "r2", "second", {"send_mode": "queue"})
    assert first["state"] == second["state"] == "queued"
    assert runtime.submit("send-1", sid, "m1", "r1", "first", {"send_mode": "queue"}) == first
    runtime.start({sid: sid})
    _wait(lambda: len(calls.read_text().splitlines()) == 2 if calls.exists() else False)
    _wait(lambda: runtime.observe(sid, view="snapshot")["rest"]["confirmed"])
    rows = [json.loads(line) for line in calls.read_text().splitlines()]
    assert all(row["cwd"] == runtime.describe(sid)["path"] for row in rows)
    if engine == "claude":
        assert all("chosen" in row["args"] and "high" in " ".join(row["args"]) for row in rows)
    assert "--dangerously-skip-permissions" not in rows[0]["args"]
    assert "--dangerously-bypass-approvals-and-sandbox" not in rows[0]["args"]
    if engine == "claude":
        assert "--session-id" in rows[0]["args"]
        assert "--resume" in rows[1]["args"]
    else:
        requests = [
            json.loads(line) for line in Path(str(calls) + ".threads").read_text().splitlines()
        ]
        assert [method for method, _ in requests] == ["thread/start", "thread/resume"]
        for _, params in requests:
            assert params["model"] == "chosen"
            assert params["config"] == {"model_reasoning_effort": "high"}
        assert runtime.describe(sid)["native_id"] == "22222222-2222-4222-8222-222222222222"
    observed = runtime.observe(sid, view="events", limit=2)
    assert len(observed["events"]) == 2 and observed["has_more"]
    assert observed["events"][0]["event"]["kind"] == "input"
    assert runtime.observe(sid, view="receipt", prompt="first")["receipt"]["state"] == "picked_up"
    assert (
        runtime.observe(sid, view="snapshot")["snapshot"]["configuration"]["requested"]["model"]
        == "chosen"
    )
    try:
        archived = runtime.close_session("close-1", sid)
        assert archived == {"session_id": sid, "state": "archived"}
        assert runtime.close_session("close-1", sid) == archived
        assert not Path(runtime.describe(sid)["path"]).exists()
        assert runtime.observe(sid, view="events", limit=2)["events"] == observed["events"]
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("change", ["tracked", "untracked", "ignored", "assume-unchanged"])
def test_archive_retains_local_work(tmp_path, change):
    config, _ = _fixture(tmp_path)
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    path = Path(runtime.describe(sid)["path"])
    if change == "ignored":
        (config.repo / ".git" / "info" / "exclude").write_text(".env\n")
        changed = path / ".env"
    elif change == "untracked":
        changed = path / "report.txt"
    else:
        changed = path / "README.md"
    if change == "assume-unchanged":
        subprocess.run(
            ["git", "-C", str(path), "update-index", "--assume-unchanged", changed.name],
            check=True,
        )
    changed.write_text("local work\n")
    result = runtime.close_session("close", sid)
    assert result["state"] == "archived"
    assert "Worktree retained" in result["warning"]
    assert changed.read_text() == "local work\n"


def test_archive_preserves_detached_commit(tmp_path):
    config, _ = _fixture(tmp_path)
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    path = Path(runtime.describe(sid)["path"])
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "session work",
        ],
        check=True,
    )
    head = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"])
    assert "warning" not in runtime.close_session("close", sid)
    assert not path.exists()
    assert (
        subprocess.check_output(
            ["git", "-C", str(config.repo), "rev-parse", f"refs/flotilla/archives/{sid}"]
        )
        == head
    )


@pytest.mark.parametrize("edited", [False, True])
def test_archive_recognizes_provisioned_env_copy(tmp_path, edited):
    config, _ = _fixture(tmp_path)
    config.archive_env_source = tmp_path / "canonical.env"
    config.archive_env_source.write_text("canonical\n")
    (config.repo / ".git" / "info" / "exclude").write_text(".env\n")
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    path = Path(runtime.describe(sid)["path"])
    (path / ".env").write_text("edited\n" if edited else "canonical\n")
    result = runtime.close_session("close", sid)
    assert ("warning" in result) is edited
    assert path.exists() is edited
    assert config.archive_env_source.read_text() == "canonical\n"


@pytest.mark.parametrize("cache_kind", ["allowed", "other", "symlink", "nested-repo"])
def test_archive_recognizes_opted_in_ignored_cache_directory(tmp_path, cache_kind):
    config, _ = _fixture(tmp_path)
    config.archive_cache_dirs = ["node_modules"]
    (config.repo / ".git" / "info" / "exclude").write_text("node_modules\nother-cache\n")
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    path = Path(runtime.describe(sid)["path"])
    cache = path / "nested" / ("other-cache" if cache_kind == "other" else "node_modules")
    cache.parent.mkdir()
    if cache_kind == "symlink":
        cache.symlink_to(config.repo, target_is_directory=True)
    else:
        cache.mkdir()
        (cache / "generated").write_text("package\n")
        if cache_kind == "nested-repo":
            subprocess.run(["git", "init", "-q", str(cache / "local")], check=True)
    result = runtime.close_session("close", sid)
    assert ("warning" in result) is (cache_kind != "allowed")
    assert path.exists() is (cache_kind != "allowed")
    assert (config.repo / "README.md").is_file()


def test_archive_retains_worktree_with_nested_linux_mount(tmp_path, monkeypatch):
    config, _ = _fixture(tmp_path)
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    path = Path(runtime.describe(sid)["path"])
    mount = os.fsencode(path.resolve() / "directory with spaces").replace(b" ", rb"\040")
    read_bytes = Path.read_bytes

    def read_mountinfo(self):
        if self == Path("/proc/self/mountinfo"):
            return b"42 1 0:25 / / rw - overlay overlay rw\n" + (
                b"43 42 0:25 /shared " + mount + b" rw - overlay overlay rw\n"
            )
        return read_bytes(self)

    monkeypatch.setattr("slack_conductor.headless.archive.sys.platform", "linux")
    monkeypatch.setattr(Path, "read_bytes", read_mountinfo)
    result = runtime.close_session("close", sid)
    assert "mount point" in result["warning"]
    assert path.is_dir()


def test_archive_recognizes_ignored_cache_children(tmp_path):
    config, _ = _fixture(tmp_path)
    config.archive_cache_dirs = [".ruff_cache"]
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    path = Path(runtime.describe(sid)["path"])
    cache = path / ".ruff_cache"
    cache.mkdir()
    (cache / ".gitignore").write_text("*\n")
    (cache / "CACHEDIR.TAG").write_text("cache marker\n")
    (cache / "version").mkdir()
    (cache / "version" / "entry").write_text("cache data\n")
    assert "warning" not in runtime.close_session("close", sid)
    assert not path.exists()


def test_archive_retains_checkout_with_another_worktree_gitfile(tmp_path):
    config, _ = _fixture(tmp_path)
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    other = runtime.create("other", {})["session_id"]
    path = Path(runtime.describe(sid)["path"])
    other_path = Path(runtime.describe(other)["path"])
    (path / ".git").write_bytes((other_path / ".git").read_bytes())
    result = runtime.close_session("close", sid)
    assert "Git registration" in result["warning"]
    assert path.is_dir()
    assert other_path.is_dir()


def test_archive_stops_the_active_worker_before_reclaiming(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    path = Path(runtime.describe(sid)["path"])
    runtime.submit("slow", sid, "m1", "r1", "slow", {})
    runtime.submit("later", sid, "m2", "r2", "later", {})
    runtime.start({})
    try:
        _wait(
            lambda: (
                runtime.observe(sid, view="receipt", prompt="slow")["receipt"]["state"]
                == "picked_up"
            )
        )
        assert "warning" not in runtime.close_session("close", sid)
        assert not path.exists()
        assert sid not in runtime._processes
        with runtime.store.connect() as db:
            assert [row[0] for row in db.execute("SELECT state FROM turns")] == [
                "cancelled",
                "cancelled",
            ]
    finally:
        runtime.shutdown()


def test_resumed_turn_only_publishes_its_own_events(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    runtime.start({})
    try:
        for message in ("original", "resume-with-stopped-job"):
            runtime.submit(f"send:{message}", sid, message, message, message, {})
            _wait(
                lambda prompt=message: runtime.observe(sid, view="receipt", prompt=prompt)[
                    "receipt"
                ]["seq"]
            )
            _wait(lambda: runtime.observe(sid, view="snapshot")["rest"]["confirmed"])
        rows = [
            row["event"]
            for row in runtime.observe(sid, view="events")["events"]
            if row["message_id"] == "resume-with-stopped-job"
        ]
        assert [e["kind"] for e in rows] == ["input", "started", "update", "result"]
        assert rows[-1]["text"] == "claude answer"
    finally:
        runtime.shutdown()


def test_ambiguous_restart_blocks_replay_and_steering(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    runtime.submit("send", sid, "m", "r", "first", {"send_mode": "queue"})
    with runtime.store.connect() as db:
        db.execute("UPDATE turns SET state='launching' WHERE session_id=?", (sid,))
    restarted = HeadlessRuntime(config)
    restarted.start({sid: sid})
    time.sleep(0.1)
    assert not calls.exists()
    assert restarted.observe(sid, view="snapshot")["freshness"] == "fresh"
    assert restarted.observe(sid, view="snapshot")["rest"]["confirmed"] is False
    with pytest.raises(Unsupported, match="explicit recovery"):
        restarted.submit("new", sid, "m2", "r2", "second", {"send_mode": "queue"})
    with pytest.raises(Unsupported, match="steering"):
        restarted.submit("steer", sid, "m3", "r3", "steer", {"send_mode": "steer"})
    with pytest.raises(ValueError, match="binding"):
        restarted.bind({"unknown": "unknown"})
    restarted.shutdown()


def test_retries_busy_commit_without_replaying_transaction(tmp_path, monkeypatch):
    store = Store(tmp_path / "headless.sqlite")
    connect = sqlite3.connect
    attempts = []
    reader = connect(store.path)
    reader.execute("BEGIN")
    reader.execute("SELECT id FROM commands").fetchall()

    class ShortTimeoutWriter(sqlite3.Connection):
        def commit(self):
            attempts.append(self.in_transaction)
            try:
                super().commit()
            except sqlite3.OperationalError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
                reader.rollback()
                raise

    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda path, **_: connect(path, timeout=0, factory=ShortTimeoutWriter),
    )
    try:
        with store.connect() as writer:
            Store.record(writer, "one", "create", {}, {"accepted": True})
        assert attempts == [True, True]
        assert store.command("one", "create", {}) == {"accepted": True}
    finally:
        reader.close()


@pytest.mark.parametrize(
    "code, failing_event",
    [
        (sqlite3.SQLITE_CANTOPEN, "result"),
        (sqlite3.SQLITE_FULL, "result"),
        (sqlite3.SQLITE_BUSY, "result"),
        (sqlite3.SQLITE_BUSY, "input"),
    ],
)
def test_recovers_storage_loss_without_relaunching_or_publishing_result(
    tmp_path, monkeypatch, code, failing_event
):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    runtime.submit("send", sid, "m", "r", "first", {"send_mode": "queue"})
    runtime.submit("queued", sid, "m2", "r2", "second", {"send_mode": "queue"})
    append = runtime.events.append
    settle = runtime._settle_storage_loss
    storage_available = threading.Event()
    waiting_for_disk = threading.Event()

    def storage_error():
        exc = sqlite3.OperationalError("journal storage failure")
        exc.sqlite_errorcode = code
        return exc

    def append_event(session_id, row, **kwargs):
        if row["event"]["kind"] == failing_event:
            raise storage_error()
        return append(session_id, row, **kwargs)

    def settle_when_writable(turn):
        if not storage_available.is_set():
            waiting_for_disk.set()
            raise storage_error()
        settle(turn)

    monkeypatch.setattr(runtime.events, "append", append_event)
    monkeypatch.setattr(runtime, "_settle_storage_loss", settle_when_writable)
    try:
        runtime.start({sid: sid})
        assert waiting_for_disk.wait(5)
        assert not runtime._processes
        assert runtime.store.session(sid)["activity"] == "working"
        picked_up = failing_event == "result"
        receipt = runtime.observe(sid, view="receipt", prompt="first")["receipt"]
        assert receipt["state"] == ("picked_up" if picked_up else "queued")
        storage_available.set()
        _wait(lambda: runtime.store.session(sid)["activity"] == "attention")
        view = runtime.observe(sid)
        first = runtime.observe(sid, view="receipt", prompt="first")["receipt"]
        assert first["state"] == ("picked_up" if picked_up else "launch_unconfirmed")
        if picked_up:
            assert view["snapshot"]["runtime"]["storage_interrupted_turn"] == first["segment_id"]
        assert view["snapshot"]["status"] == "needs_user_input"
        assert not view["snapshot"]["runtime"]["jobs"]
        assert not view["rest"]["confirmed"]
        assert not view["rest"]["result_candidate"]
        assert not any(row["event"]["kind"] == "result" for row in view["events"])
        assert runtime.observe(sid, view="receipt", prompt="second")["receipt"]["state"] == "queued"
        assert len(calls.read_text().splitlines()) == 1
    finally:
        runtime.shutdown()


def test_missing_completion_requires_attention(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    runtime.submit("send", sid, "m", "r", "no-result", {"send_mode": "queue"})
    runtime.start({sid: sid})
    _wait(lambda: runtime.describe(sid)["activity"] == "attention")
    assert runtime.observe(sid, view="snapshot")["rest"]["confirmed"] is False
    assert (
        runtime.observe(sid, view="receipt", prompt="no-result")["receipt"]["state"] == "picked_up"
    )
    runtime.shutdown()


def test_missing_launch_acknowledgement_reports_unconfirmed_receipt(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    runtime.submit("send", sid, "m", "r", "no-ack", {})
    runtime.submit("next", sid, "m2", "r2", "next", {})
    runtime.start({sid: sid})
    try:
        _wait(lambda: runtime.describe(sid)["activity"] == "attention")
        assert runtime.observe(sid, view="receipt", prompt="no-ack")["receipt"] == {
            "state": "launch_unconfirmed",
            "seq": None,
            "segment_id": None,
        }
        assert runtime.observe(sid, view="receipt", prompt="next")["receipt"]["state"] == "queued"
        assert len(calls.read_text().splitlines()) == 1
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("prompt", ["background", "background-early"])
def test_background_steering_waits_for_callback_result(tmp_path, monkeypatch, prompt):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    runtime.start({sid: sid})
    try:
        runtime.submit("send", sid, "m", "r", prompt, {})
        _wait(lambda: runtime.observe(sid)["rest"]["result_candidate"])
        assert runtime.observe(sid)["rest"]["pending_jobs"] == (
            ["job"] if prompt == "background" else []
        )
        assert runtime.observe(sid)["snapshot"]["status"] == "working"

        def steer():
            return runtime.submit("steer", sid, "m2", "r2", "stop", {"send_mode": "steer"})

        if prompt == "background-early":
            receipt = steer()
            assert receipt["state"] == "queued"
            assert steer() == receipt
            assert runtime.observe(sid, prompt="stop")["receipt"]["state"] == "queued"
        else:
            assert steer()["state"] == "pending"
            _wait(lambda: runtime.observe(sid, prompt="stop")["receipt"]["state"] == "picked_up")
            _wait(lambda: not runtime.observe(sid)["rest"]["pending_jobs"])
            assert steer()["state"] == "picked_up"
        assert not runtime.observe(sid)["rest"]["confirmed"]
        Path(str(calls) + ".release").touch()
        if prompt == "background-early":
            _wait(lambda: runtime.observe(sid, prompt="stop")["receipt"]["state"] == "picked_up")
        _wait(lambda: runtime.observe(sid)["rest"]["confirmed"])
        observed = runtime.observe(sid)
        assert observed["events"][-1]["event"]["text"] == "claude answer"
        launches = [json.loads(line)["args"] for line in calls.read_text().splitlines()]
        if prompt == "background-early":
            assert len(launches) == 2 and "--resume" in launches[-1]
        else:
            assert len(launches) == 1
    finally:
        runtime.shutdown()


def test_background_stream_exit_finishes_with_unknown_outcome(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    runtime.submit("send", sid, "m", "r", "background-exit", {})
    runtime.start({sid: sid})
    try:
        _wait(lambda: runtime.observe(sid)["rest"]["result_candidate"])
        _wait(lambda: runtime.observe(sid)["rest"]["confirmed"])
        observed = runtime.observe(sid)
        assert observed["rest"]["pending_jobs"] == []
        assert observed["events"][-2]["event"]["status"] == "interrupted"
        assert observed["events"][-1]["event"]["error"]
        assert "outcome is unknown" in observed["events"][-1]["event"]["text"]
    finally:
        runtime.shutdown()


def test_background_notification_folded_into_foreground_result(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    runtime.submit("send", sid, "m", "r", "background-folded", {})
    runtime.start({sid: sid})
    try:
        _wait(lambda: runtime.observe(sid)["rest"]["result_candidate"])
        _wait(lambda: runtime.observe(sid)["rest"]["confirmed"])
        results = [
            row["event"]
            for row in runtime.observe(sid)["events"]
            if row["event"]["kind"] == "result"
        ]
        assert [result["text"] for result in results] == ["Combined answer"]
    finally:
        runtime.shutdown()


def test_job_finishing_during_callback_keeps_its_own_callback_pending(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    runtime.submit("send", sid, "m", "r", "background-overlap", {})
    runtime.start({sid: sid})
    try:

        def first_callback_observed():
            events = runtime.observe(sid)["events"]
            return events and events[-1]["event"].get("text") == "First callback"

        _wait(first_callback_observed)
        observed = runtime.observe(sid)
        assert observed["rest"]["pending_jobs"] == []
        assert not observed["rest"]["confirmed"]
        Path(str(calls) + ".release").touch()
        _wait(lambda: runtime.observe(sid)["rest"]["confirmed"])
        assert runtime.observe(sid)["events"][-1]["event"]["text"] == "claude answer"
    finally:
        runtime.shutdown()


def test_live_child_keeps_claude_open_after_last_reported_job(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    monkeypatch.setattr("slack_conductor.headless.execution.CALLBACK_START_GRACE", 0.1)
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    runtime.submit("send", sid, "m", "r", "background-live-child", {})
    runtime.start({sid: sid})
    try:
        _wait(
            lambda: any(
                row["event"].get("job_id") == "waiter" and row["event"]["kind"] == "job_finished"
                for row in runtime.observe(sid)["events"]
            )
        )
        assert not runtime.observe(sid)["rest"]["confirmed"]
        Path(str(calls) + ".release").touch()
        _wait(lambda: runtime.observe(sid)["rest"]["confirmed"])
        result = runtime.observe(sid)["events"][-1]["event"]
        assert result["text"] == "Child callback"
        assert not result["error"]
    finally:
        runtime.shutdown()


@pytest.mark.parametrize(
    ("prompt", "detail"),
    [
        ("background-live-child-lost", "outcome is unknown"),
        ("background-no-callback", "before it returned the follow-up answer"),
    ],
)
def test_live_child_stream_exit_preserves_progress_as_failed(tmp_path, monkeypatch, prompt, detail):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    monkeypatch.setattr("slack_conductor.headless.execution.CALLBACK_START_GRACE", 0.1)
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    runtime.submit("send", sid, "m", "r", prompt, {})
    runtime.start({sid: sid})
    try:
        _wait(lambda: runtime.observe(sid)["rest"]["result_candidate"])
        Path(str(calls) + ".release").touch()
        _wait(lambda: runtime.observe(sid)["rest"]["confirmed"])
        result = runtime.observe(sid)["events"][-1]["event"]
        assert result["error"]
        assert result["text"].startswith("Waiting\n\n")
        assert detail in result["text"]
    finally:
        runtime.shutdown()


@pytest.mark.parametrize(
    "prior_state", ["legacy", "working", "working_unflushed", "working_callback", "question"]
)
def test_restart_reconciles_background_job_without_relaunch(tmp_path, monkeypatch, prior_state):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    native_id = runtime.describe(sid)["native_id"]
    original = runtime.submit("send", sid, "m", "r", "background", {})
    with runtime.store.connect() as db:
        turn = db.execute("SELECT * FROM turns WHERE session_id=?", (sid,)).fetchone()
        db.execute("UPDATE turns SET state='launching' WHERE id=?", (turn["id"],))
    runtime._pickup(turn)
    runtime._event(turn, "assistant", {"kind": "job_started", "job_id": "job"})
    if prior_state == "question":
        runtime._event(turn, "assistant", {"kind": "update", "parts": [{"kind": "question"}]})
    runtime._event(turn, "assistant", {"kind": "result", "text": "Waiting"})
    finished = prior_state in {"working_unflushed", "working_callback"}
    if prior_state == "working_callback":
        runtime._event(
            turn, "assistant", {"kind": "job_finished", "job_id": "job", "status": "completed"}
        )
    with runtime.store.connect() as db:
        db.execute(
            "INSERT INTO jobs VALUES (?,'job',?)", (sid, "finished" if finished else "active")
        )
        if prior_state.startswith("working"):
            db.execute("UPDATE sessions SET activity='working' WHERE id=?", (sid,))
        else:
            db.execute("UPDATE turns SET state='attention' WHERE id=?", (turn["id"],))
            db.execute(
                "UPDATE sessions SET activity='attention',attention_reason='question_or_job' WHERE id=?",
                (sid,),
            )
    restarted = HeadlessRuntime(config)
    restarted.start({sid: sid})
    try:
        assert not calls.exists()
        assert restarted.submit("send", sid, "m", "r", "background", {}) == original
        if prior_state == "question":
            assert not restarted.observe(sid)["rest"]["confirmed"]
            with pytest.raises(Unsupported, match="explicit recovery"):
                restarted.submit("next", sid, "m2", "r2", "next", {})
            return
        assert restarted.observe(sid)["rest"]["confirmed"]
        expected = "follow-up answer" if prior_state == "working_callback" else "outcome is unknown"
        assert expected in restarted.observe(sid)["events"][-1]["event"]["text"]
        resumed_after = restarted.observe(sid, view="cursor")["cursor"]
        restarted.submit("next", sid, "m2", "r2", "stale-job", {"send_mode": "steer"})
        _wait(lambda: restarted.observe(sid, prompt="stale-job")["receipt"]["state"] == "picked_up")
        _wait(lambda: restarted.observe(sid)["rest"]["confirmed"])
        assert all(
            row["event"]["kind"] != "job_finished"
            for row in restarted.observe(sid, after=resumed_after, view="events")["events"]
        )
        assert ["--resume", native_id] == json.loads(calls.read_text())["args"][-6:-4]
    finally:
        restarted.shutdown()


def test_interrupt_cancels_queue_and_new_submit_resumes(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    runtime.submit("slow", sid, "m1", "r1", "slow", {"send_mode": "queue"})
    runtime.submit("later", sid, "m2", "r2", "later", {"send_mode": "queue"})
    runtime.start({sid: sid})
    _wait(lambda: bool(runtime._processes))
    _wait(calls.exists)
    assert runtime.interrupt("stop", sid) == {"session_id": sid, "state": "interrupted"}
    assert runtime.interrupt("stop", sid) == {"session_id": sid, "state": "interrupted"}
    _wait(lambda: not runtime._processes)
    with runtime.store.connect() as db:
        states = [row[0] for row in db.execute("SELECT state FROM turns ORDER BY rowid")]
    assert states == ["cancelled", "cancelled"]
    assert runtime.observe(sid, view="receipt", prompt="later")["receipt"] == {
        "state": "launch_unconfirmed",
        "seq": None,
        "segment_id": None,
    }
    assert len(calls.read_text().splitlines()) == 1
    # Simulate the old engine dying before it could retire its job rows.
    with runtime.store.connect() as db:
        db.execute("INSERT INTO jobs VALUES (?,'orphan','active')", (sid,))
    runtime.submit("fresh", sid, "m3", "r3", "fresh", {"send_mode": "queue"})
    _wait(lambda: len(calls.read_text().splitlines()) == 2)
    _wait(lambda: runtime.observe(sid, view="snapshot")["rest"]["confirmed"])
    with runtime.store.connect() as db:
        assert (
            db.execute(
                "SELECT state FROM jobs WHERE session_id=? AND id='orphan'", (sid,)
            ).fetchone()[0]
            == "finished"
        )
        # Existing idle installations should recover without needing another prompt.
        db.execute("UPDATE jobs SET state='active' WHERE session_id=? AND id='orphan'", (sid,))
    rest = runtime.observe(sid, view="snapshot")["rest"]
    assert rest["confirmed"] and not rest["pending_jobs"]
    runtime.shutdown()


def test_terminate_kills_child_after_leader_exits(tmp_path):
    marker = tmp_path / "survived"
    child = tmp_path / "child.py"
    child.write_text("import sys,time\ntime.sleep(0.5)\nopen(sys.argv[1], 'w').write('survived')\n")
    leader = tmp_path / "leader.py"
    leader.write_text(
        "import subprocess,sys\nsubprocess.Popen([sys.executable,sys.argv[1],sys.argv[2]])\n"
    )
    process = launch([os.sys.executable, str(leader), str(child), str(marker)], tmp_path)
    process.wait(timeout=2)
    terminate(process)
    process.stdout.close()
    time.sleep(0.7)
    assert not marker.exists()


@pytest.mark.parametrize(
    ("engine", "case"),
    [
        ("codex", "steer-me"),
        ("codex", "reject-steer"),
        ("codex", "disconnect-steer"),
        ("claude", "steer-me"),
        ("claude", "finish-before-replay"),
    ],
)
def test_native_steering(tmp_path, monkeypatch, engine, case):
    config, calls = _fixture(tmp_path, engine)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    assert runtime.describe(sid)["capabilities"]["steer"]
    # Steering an idle session begins its first turn.
    assert (
        runtime.submit("start", sid, "m1", "run-original", case, {"send_mode": "steer"})["state"]
        == "queued"
    )
    runtime.start({sid: sid})
    try:
        _wait(lambda: sid in runtime._active_turns)

        def steer():
            return runtime.submit(
                "steer", sid, "m2", "run-unused", "redirect", {"send_mode": "steer"}
            )

        if engine == "claude":
            submitted = steer()
            assert submitted["state"] == "pending" and steer() == submitted
            assert (
                runtime.observe(sid, prompt="redirect", view="receipt")["receipt"]["state"]
                == "pending"
            )
            assert runtime.describe(sid)["activity"] == "working"
            Path(str(calls) + ".release").touch()
            _wait(lambda: runtime.describe(sid)["activity"] != "working")
        if case == "reject-steer":
            for _ in range(2):
                with pytest.raises(Unsupported, match="no longer accepts steering"):
                    steer()
            expected = "rejected"
        elif case in {"disconnect-steer", "finish-before-replay"}:
            result = steer()
            assert result["state"] == "uncertain" and result["warning"]
            assert steer() == result
            expected = "uncertain"
        else:
            result = steer()
            assert result["state"] == "picked_up" and result["run_id"] == "run-original"
            assert steer() == result
            original = runtime.observe(sid, prompt=case, view="receipt")["receipt"]
            assert original["segment_id"] == result["segment_id"]
            assert not runtime.observe(
                sid, view="later_input", after=original["seq"], segment_id=original["segment_id"]
            )["later_input"]
            expected = "picked_up"
        _wait(lambda: runtime.describe(sid)["activity"] != "working")
        assert (
            runtime.observe(sid, prompt="redirect", view="receipt")["receipt"]["state"] == expected
        )
        events = runtime.observe(sid, view="events")["events"]
        if case == "steer-me":
            assert all(event["turn_id"] == result["segment_id"] for event in events)
            assert events[-1]["event"]["kind"] == "result"
            assert events[-1]["event"]["text"] == "redirect"
        if case == "finish-before-replay":
            assert events[-1]["event"]["text"] == "claude answer"
            assert runtime.describe(sid)["activity"] == "idle"
        assert len(calls.read_text().splitlines()) == 1
    finally:
        runtime.shutdown()


def test_codex_native_default_is_independent_of_configured_claude_model(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path, "claude")
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {"engine": "codex"})["session_id"]
    assert runtime.describe(sid)["configuration"]["requested"]["model"] is None
    runtime.submit("one", sid, "m1", "r1", "task one", {})
    runtime.submit("two", sid, "m2", "r2", "task two", {})
    runtime.start({sid: sid})
    try:
        _wait(lambda: runtime.observe(sid, prompt="task two", view="receipt")["receipt"]["seq"])
        _wait(lambda: runtime.describe(sid)["activity"] == "idle")
        observed = runtime.describe(sid)["configuration"]
        assert observed["effective"]["model"] == "discovered-codex"
        threads = Path(str(calls) + ".threads").read_text().splitlines()
        assert [json.loads(line)[1]["model"] for line in threads] == ["discovered-codex"] * 2
    finally:
        runtime.shutdown()


def test_new_sessions_fetch_the_configured_branch_and_reject_stale_fallback(tmp_path):
    config, _ = _fixture(tmp_path)
    config.worktree_base = "upstream/release/main"
    origin = tmp_path / "upstream"

    def git(path, *args):
        return subprocess.check_output(
            ["git", "-C", str(path), *args], text=True, stderr=subprocess.PIPE
        ).strip()

    git(tmp_path, "clone", "-q", str(config.repo), str(origin))
    git(origin, "switch", "-c", "release/main")
    git(config.repo, "remote", "add", "upstream", str(origin))
    local_head = git(config.repo, "rev-parse", "HEAD")
    runtime = HeadlessRuntime(config)
    worktrees = []

    for content in ("first remote change", "second remote change"):
        (origin / "README.md").write_text(content)
        git(
            origin,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qam",
            content,
        )
        created = runtime.create(content, {})
        path = Path(runtime.describe(created["session_id"])["path"])
        worktrees.append(path)
        assert git(path, "rev-parse", "HEAD") == git(origin, "rev-parse", "HEAD")

    assert (worktrees[0] / "README.md").read_text() == "first remote change"
    assert git(config.repo, "rev-parse", "HEAD") == local_head
    assert git(config.repo, "for-each-ref", "refs/remotes/upstream") == ""

    origin.rename(tmp_path / "offline")
    assert runtime.create("second remote change", {}) == created
    with pytest.raises(RuntimeError, match="could not fetch the worktree base"):
        runtime.create("offline", {})
    assert sorted(config.workspace_root.glob("headless-sessions/*")) == sorted(worktrees)
    assert len(runtime.sessions()) == 2


def test_checkout_failure_isolated_and_same_command_can_retry(tmp_path, monkeypatch):
    from slack_conductor.headless import checkout
    from slack_conductor.remote_client import Dispatcher

    config, _ = _fixture(tmp_path)
    runtime = HeadlessRuntime(config)
    runtime.start({})
    dispatcher = Dispatcher(config, None, runtime)
    create = {
        "key": "create-a",
        "method": "runtime.create",
        "args": {"command_id": "create-a", "spec": {}},
    }
    run = subprocess.run

    def disk_full(*args, **kwargs):
        if "worktree" in args[0] and "add" in args[0]:
            raise subprocess.CalledProcessError(
                128, args[0], stderr=b"fatal: No space left on device"
            )
        return run(*args, **kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(checkout.subprocess, "run", disk_full)
            assert dispatcher.execute(create).get("retry") is True
            assert runtime.sessions() == []
            assert dispatcher.execute({"method": "runtime.probe", "args": {}})["value"]["ready"]
        created = dispatcher.execute(create)
        assert "session_id" in created["value"]
        assert dispatcher.execute(create) == created
        assert len(runtime.sessions()) == 1
    finally:
        runtime.shutdown()


def test_failed_git_hook_preserves_checkout_and_keeps_worker_ready(tmp_path):
    from slack_conductor.remote_client import Dispatcher

    config, _ = _fixture(tmp_path)
    hook = config.repo / ".git/hooks/post-checkout"
    hook.write_text("#!/bin/sh\nprintf draft > user-file\necho private-hook-output >&2\nexit 1\n")
    hook.chmod(0o700)
    runtime = HeadlessRuntime(config)
    runtime.start({})
    dispatcher = Dispatcher(config, None, runtime)
    try:
        failed = dispatcher.execute(
            {"key": "a", "method": "runtime.create", "args": {"command_id": "a", "spec": {}}}
        )
        assert "checkout" in failed["error"] and "private-hook-output" not in failed["error"]
        assert runtime.sessions() == []
        assert [
            p.read_text() for p in config.workspace_root.glob("headless-sessions/*/user-file")
        ] == ["draft"]
        hook.unlink()
        created = dispatcher.execute(
            {"key": "b", "method": "runtime.create", "args": {"command_id": "b", "spec": {}}}
        )
        assert "session_id" in created["value"]
    finally:
        runtime.shutdown()


def test_successful_checkout_survives_failed_binding_commit(tmp_path, monkeypatch):
    config, _ = _fixture(tmp_path)
    runtime = HeadlessRuntime(config)
    hook = config.repo / ".git/hooks/post-checkout"
    hook.write_text("#!/bin/sh\necho ran >> hook-runs\n")
    hook.chmod(0o700)

    def fail_commit(*args):
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(runtime.store, "record", fail_commit)
        with pytest.raises(sqlite3.OperationalError):
            runtime.create("same-command", {})
    assert runtime.sessions() == []
    restarted = HeadlessRuntime(config)
    with pytest.raises(RuntimeError, match="does not match"):
        restarted.create("same-command", {"model": "different"})
    created = restarted.create("same-command", {})
    path = Path(restarted.describe(created["session_id"])["path"])
    assert (path / "hook-runs").read_text() == "ran\n"
    assert not list(config.state_dir.glob("checkout-*.ready"))


AGY_SCRIPT = """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
sandboxed = os.environ.get('HEADLESS_AGY_SANDBOX') == '1'
expected = (['acp', '--sandbox', '--process-per-session'] if sandboxed else
            ['acp', '--process-per-session', '--dangerously-skip-permissions'])
assert args == expected, args
calls = Path(os.environ['HEADLESS_CALLS'])

def emit(**fields):
    print(json.dumps({'jsonrpc': '2.0', **fields}), flush=True)

def reply(request, **result):
    emit(id=request['id'], result=result)

def update(**fields):
    emit(method='session/update', params={
        'sessionId': 'agy-id',
        'update': fields,
    })

def receive():
    request = json.loads(sys.stdin.readline())
    with calls.open('a') as log:
        log.write(json.dumps(request) + chr(10))
    return request

prior = receive()
assert prior['method'] == 'initialize'
reply(prior, protocolVersion=1, agentCapabilities={'loadSession': True})
start = receive()
assert start['method'] in {'session/new', 'session/load', 'session/resume'}
modes = {'currentModeId': 'auto', 'availableModes': [{'id': 'auto'}, {'id': 'accept-edits'}]}
if start['method'] == 'session/new':
    reply(start, sessionId='agy-id', modes=modes, configOptions=[])
else:
    assert start['params']['sessionId'] == 'agy-id'
    reply(start, modes=modes, configOptions=[])
request = receive()
while request['method'] == 'session/set_config_option':
    assert request['params']['sessionId'] == 'agy-id'
    reply(request, configOptions=[
        {'id':'model','type':'select','currentValue':'gemini-4-neon-medium','options':[]},
        {'id':'thought_level','type':'select','currentValue':'medium','options':[]},
    ])
    request = receive()
if sandboxed:
    assert request['method'] == 'session/set_mode'
    assert request['params'] == {'sessionId': 'agy-id', 'modeId': 'accept-edits'}
    reply(request)
    update(sessionUpdate='current_mode_update', currentModeId='accept-edits')
    request = receive()
assert request['method'] == 'session/prompt'
prompt = request['params']['prompt'][0]['text']
update(sessionUpdate='agent_message_chunk', content={'type':'text','text':'provisional '})
if prompt == 'needs permission':
    emit(id='permission-1', method='session/request_permission',
         params={'sessionId': 'agy-id', 'options': [
             {'optionId': 'allow', 'kind': 'allow_once'},
             {'optionId': 'deny', 'kind': 'reject_once'},
         ]})
    decision = receive()
    assert decision['id'] == 'permission-1'
    assert decision['result'] == {'outcome': {'outcome': 'selected', 'optionId': 'deny'}}
if prompt == 'hold':
    update(sessionUpdate='tool_call', toolCallId='bash', title='Run command', kind='execute',
           status='in_progress', content=[])
    replacement = receive()
    assert replacement['method'] == 'session/prompt'
    assert replacement['params']['sessionId'] == 'agy-id'
    assert replacement['params']['prompt'][0]['text'] == 'redirect'
    reply(request, stopReason='end_turn')
    while not calls.with_suffix('.release').exists():
        time.sleep(0.02)
    request = replacement
    prompt = 'redirect'
    Path('artifact.txt').write_text('generated')
answer = prompt + ' result'
if prompt == 'redirect':
    answer += ' [generated file](artifact.txt)'
update(sessionUpdate='agent_message_chunk', content={'type':'text','text':answer})
reply(request, stopReason='end_turn')
sys.stdin.read()
"""


def _agy_fixture(tmp_path, monkeypatch):
    config, calls = _fixture(tmp_path, "agy")
    config.agy_binary = tmp_path / "agy"
    config.agy_binary.write_text(AGY_SCRIPT)
    config.agy_binary.chmod(0o755)
    monkeypatch.setenv("HEADLESS_CALLS", str(calls))
    return config, calls


def _allow_agy(config, monkeypatch):
    monkeypatch.setattr(
        "slack_conductor.headless.permissions.sys", SimpleNamespace(platform="linux")
    )
    monkeypatch.setenv("FLOTILLA_ISOLATED_WORKER", "1")
    config.engine_permission_policy = "external-sandbox"
    config.engine_model = "gemini-4-neon-medium"


@pytest.mark.parametrize("sandboxed", [False, True])
def test_agy_streams_and_resumes_after_worker_restart(tmp_path, monkeypatch, sandboxed):
    config, calls = _agy_fixture(tmp_path, monkeypatch)
    config.engine_permission_policy = "read-only"
    runtime = HeadlessRuntime(config)
    assert "agy" not in runtime.probe()["configuration"]["engines"]
    with pytest.raises(Unsupported, match="external-sandbox"):
        runtime.create("unsupported", {})
    if sandboxed:
        monkeypatch.setattr(
            "slack_conductor.headless.agy_stream.sys", SimpleNamespace(platform="darwin")
        )
        monkeypatch.setenv("HEADLESS_AGY_SANDBOX", "1")
        config.engine_permission_policy = "workspace-write"
    else:
        _allow_agy(config, monkeypatch)

    assert runtime.probe()["configuration"]["engine_capabilities"]["agy"] == {
        "queue": True,
        "steer": True,
    }
    sid = runtime.create("agy-create", {})["session_id"]

    for prompt in ("first", "second"):
        runtime = HeadlessRuntime(config)
        runtime.submit(prompt, sid, f"message-{prompt}", f"run-{prompt}", prompt, {})
        runtime.start({sid: sid})
        try:
            _wait(
                lambda runtime=runtime, prompt=prompt: (
                    runtime.describe(sid)["activity"] == "idle"
                    and any(
                        row["event"].get("text") == f"provisional {prompt} result"
                        for row in runtime.observe(sid)["events"]
                    )
                )
            )
            assert runtime.describe(sid)["native_id"] == "agy-id"
        finally:
            runtime.shutdown()

    events = [row["event"] for row in runtime.observe(sid)["events"]]
    assert [event["text"] for event in events if event["kind"] == "text_delta"] == [
        "provisional ",
        "first result",
        "provisional ",
        "second result",
    ]
    assert [event["text"] for event in events if event["kind"] == "result"] == [
        "provisional first result",
        "provisional second result",
    ]
    methods = [json.loads(line)["method"] for line in calls.read_text().splitlines()]
    assert methods.count("session/new") == 1
    assert methods.count("session/resume") == 1
    assert methods.count("session/set_mode") == (2 if sandboxed else 0)


def test_agy_workspace_write_surfaces_declined_approval(tmp_path, monkeypatch):
    config, _ = _agy_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "slack_conductor.headless.agy_stream.sys", SimpleNamespace(platform="darwin")
    )
    monkeypatch.setenv("HEADLESS_AGY_SANDBOX", "1")
    config.engine_permission_policy = "workspace-write"
    runtime = HeadlessRuntime(config)
    sid = runtime.create("agy-create", {})["session_id"]

    def results():
        return [
            row["event"]
            for row in runtime.observe(sid)["events"]
            if row["event"]["kind"] == "result"
        ]

    runtime.submit("denied", sid, "message", "run", "needs permission", {})
    runtime.start({sid: sid})
    try:
        _wait(results)
    finally:
        runtime.shutdown()
    results = results()
    assert len(results) == 1
    assert results[0]["error"]
    assert results[0]["text"] == (
        "Antigravity requested tool approval that the headless worker cannot grant."
    )


@pytest.mark.parametrize("interrupt", [False, True])
def test_agy_native_steering_owns_active_turn_and_preserves_queue(tmp_path, monkeypatch, interrupt):
    config, calls = _agy_fixture(tmp_path, monkeypatch)
    _allow_agy(config, monkeypatch)
    runtime = HeadlessRuntime(config)
    sid = runtime.create("create", {})["session_id"]
    assert runtime.describe(sid)["capabilities"]["steer"]
    runtime.submit("start", sid, "original", "original-run", "hold", {"send_mode": "steer"})
    runtime.start({sid: sid})
    try:
        _wait(lambda: sid in runtime._active_turns)
        runtime.submit("queue", sid, "queued", "queued-run", "follow-up", {"send_mode": "queue"})

        def steer():
            return runtime.submit(
                "steer", sid, "steering", "run-unused", "redirect", {"send_mode": "steer"}
            )

        pending = steer()
        assert pending["state"] == "pending"
        assert steer() == pending
        _wait(lambda: '"redirect"' in calls.read_text())
        assert runtime.describe(sid)["activity"] == "working"
        assert not any(row["event"]["kind"] == "result" for row in runtime.observe(sid)["events"])
        if interrupt:
            receipt = runtime.interrupt("stop", sid)
            assert receipt["state"] == "interrupted"
            assert runtime.interrupt("stop", sid) == receipt
            _wait(lambda: sid not in runtime._processes)
            assert runtime.describe(sid)["activity"] == "attention"
            assert steer()["state"] == "uncertain"
            assert '"follow-up"' not in calls.read_text()
            return

        calls.with_suffix(".release").touch()
        _wait(
            lambda: any(
                row["run_id"] == "queued-run" and row["event"]["kind"] == "result"
                for row in runtime.observe(sid)["events"]
            )
        )
        accepted = steer()
        assert accepted["state"] == "picked_up"
        assert accepted["run_id"] == "original-run"
        assert accepted["segment_id"] == pending["segment_id"]
        events = runtime.observe(sid)["events"]
        assert any(
            part["kind"] == "tool" for row in events for part in row["event"].get("parts", [])
        )
        results = [row for row in events if row["event"]["kind"] == "result"]
        assert [row["run_id"] for row in results] == ["original-run", "queued-run"]
        result = results[0]["event"]["text"]
        assert "redirect result" in result
        assert sum(row["message_id"] == "steering" for row in events) == 1
        plan = runtime.files(
            "files.prepare",
            {
                "key": "agy-reply",
                "workspace_id": sid,
                "session_id": sid,
                "status": {"event_key": "agy-reply", "result": result},
            },
        )
        assert len(plan["files"]) == 1
        assert plan["files"][0]["name"] == "artifact.txt" and not plan["files"][0]["error"]
        assert calls.read_text().count('"redirect"') == 1
    finally:
        runtime.shutdown()
