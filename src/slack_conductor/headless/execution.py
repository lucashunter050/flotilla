"""Queued turn dispatch, native process observation, and durable pickup."""

import errno
import json
import logging
import sqlite3
import subprocess
import threading
import time

from .agy_acp import AgyACP
from .claude_archive import project_directory
from .claude_stream import ClaudeStream
from .codex_images import attach_images, generated_image
from .codex_server import CodexServer, text_input
from .disk import DiskPressure, disk_retry_delay
from .engines import codex_notification, codex_thread_options, command, decode
from .process_host import launch, terminate
from .store import is_busy

TERMINAL_JOB_STATES = {"completed", "failed", "stopped", "cancelled", "canceled", "interrupted"}
CALLBACK_START_GRACE = 5
log = logging.getLogger(__name__)


def _journal_unavailable(exc):
    if isinstance(exc, OSError):
        return exc.errno in {errno.ENOSPC, errno.EDQUOT}
    return (
        is_busy(exc)
        or isinstance(exc, sqlite3.OperationalError)
        and getattr(exc, "sqlite_errorcode", 0) & 0xFF
        in {sqlite3.SQLITE_FULL, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR}
    )


class Execution:
    def _event(self, turn, role, event):
        saved = self.events.append(
            turn["session_id"],
            {
                "turn_id": turn["id"],
                "role": role,
                "event": event,
                "message_id": turn["message_id"],
                "run_id": turn["run_id"],
            },
        )
        if event.get("kind") == "result":
            with self.store.connect() as db:
                db.execute("UPDATE turns SET result_seq=? WHERE id=?", (saved["seq"], turn["id"]))
        return saved

    def _dispatch_loop(self):
        while not self._stop.is_set():
            try:
                dispatched = self._dispatch_turn()
            except (OSError, sqlite3.OperationalError) as exc:
                if not _journal_unavailable(exc):
                    raise
                log.warning("Headless dispatcher journal unavailable: %s", exc)
                self._stop.wait(5)
                continue
            if not dispatched:
                self._wake.wait(0.5)
                self._wake.clear()

    def _dispatch_turn(self):
        turn = self.store.next_turn(time.time())
        if turn is None:
            return False
        sid = turn["session_id"]
        with self._lock:
            if self._stop.is_set() or (sid in self._workers and self._workers[sid].is_alive()):
                return False
            session = self._session(sid)
            if session["state"] != "active" or session["activity"] != "idle":
                return True
            try:
                self.disk.require_launch(session)
            except DiskPressure:
                self._wait_for_disk(turn, "queued")
                return True
            except OSError:
                # The launch path will report filesystem access failures for this turn.
                pass
            with self.store.connect() as db:
                claimed = db.execute(
                    "UPDATE turns SET state='launching',disk_retry_at=0 "
                    "WHERE id=? AND state='queued' "
                    "AND EXISTS (SELECT 1 FROM sessions WHERE id=? AND state='active' AND activity='idle')",
                    (turn["id"], sid),
                ).rowcount
                if not claimed:
                    return True
                # Each turn owns a fresh engine process. A cancelled or crashed
                # predecessor can leave job rows behind when its cleanup is cut short.
                db.execute(
                    "UPDATE jobs SET state='finished' WHERE session_id=? AND state='active'", (sid,)
                )
                db.execute("UPDATE sessions SET activity='working' WHERE id=?", (sid,))
            worker = threading.Thread(target=self._run_turn, args=(turn,), daemon=True)
            self._workers[sid] = worker
            worker.start()
            return True

    def _wait_for_disk(self, turn, state):
        delay = disk_retry_delay(turn["disk_retry_delay"])
        with self.store.connect() as db:
            deferred = db.execute(
                "UPDATE turns SET state='queued',disk_retry_at=?,disk_retry_delay=? "
                "WHERE id=? AND state=?",
                (time.time() + delay, delay, turn["id"], state),
            ).rowcount
            if deferred and state == "launching":
                db.execute(
                    "UPDATE sessions SET activity='idle' WHERE id=? AND state='active'",
                    (turn["session_id"],),
                )

    def _run_turn(self, turn):
        try:
            self._execute_turn(turn)
        except (OSError, sqlite3.OperationalError) as exc:
            if not _journal_unavailable(exc):
                raise
            log.warning("Headless journal unavailable for turn %s: %s", turn["id"], exc)
            delay = 0.5
            while not self._stop.is_set():
                try:
                    self._settle_storage_loss(turn)
                except (OSError, sqlite3.OperationalError) as recovery_error:
                    if not _journal_unavailable(recovery_error):
                        raise
                    self._stop.wait(delay)
                    delay = min(10, delay * 2)
                else:
                    self._wake.set()
                    return

    def _execute_turn(self, turn):
        sid = turn["session_id"]
        session = self._session(sid)
        first = not self._has_picked_up(sid)
        process = None
        channel = None
        result_seen = False
        result_error = False
        result_after_notification = False
        pending_jobs = set()
        live_jobs = set()
        notified_jobs = set()
        has_live_snapshot = False
        background_seen = False
        draining = False
        callback_deadline = None
        callback_running = False
        needs_attention = False
        last_output = ""
        last_result = ""
        native_known = False
        expected_native_id = session["native_id"]
        engine = session["engine"]
        is_codex = engine == "codex"
        is_claude = engine == "claude"
        is_agy = engine == "agy"
        spec = json.loads(session["spec"])
        recorded_effective = session["effective"]
        try:
            with self._lock:
                current = self._session(sid)
                with self.store.connect() as db:
                    saved = db.execute(
                        "SELECT state FROM turns WHERE id=?", (turn["id"],)
                    ).fetchone()
                if (
                    current["state"] != "active"
                    or current["activity"] != "working"
                    or saved["state"] != "launching"
                ):
                    return
                args = command(
                    self.config,
                    engine,
                    session["native_id"],
                    first=first,
                    spec=spec,
                )
                fresh_transcript = None
                if is_claude and first and session["native_id"]:
                    project = project_directory(session["path"])
                    transcript = project / f"{session['native_id']}.jsonl"
                    if not transcript.exists():
                        fresh_transcript = transcript
                try:
                    self.disk.require_launch(current)
                    process = launch(args, session["path"], duplex=True)
                except DiskPressure:
                    self._wait_for_disk(turn, "launching")
                    return
                except OSError as exc:
                    if exc.errno not in {errno.ENOSPC, errno.EDQUOT}:
                        raise
                    self._wait_for_disk(turn, "launching")
                    return
                self._processes[sid] = process
                if is_codex:
                    channel = CodexServer(process)
                elif is_agy:
                    channel = AgyACP(process)
                elif is_claude:
                    channel = ClaudeStream(
                        process,
                        resume_session=None if first else session["native_id"],
                        fresh_transcript=fresh_transcript,
                    )
            if is_codex:
                lines = self._codex_lines(channel, session, turn)
            elif is_agy:
                expected_native_id = channel.start(session["path"], spec, expected_native_id)
                if expected_native_id != session["native_id"]:
                    with self.store.connect() as db:
                        db.execute(
                            "UPDATE sessions SET native_id=? WHERE id=?", (expected_native_id, sid)
                        )
                lines = channel.lines(turn["prompt"])
            else:
                channel.start(turn["prompt"], turn["message_id"])
                lines = channel.lines(lambda: callback_deadline)
            for line in lines:
                if line is None:
                    self._drain_claude_input(sid, channel)
                    callback_deadline = None
                    draining = True
                    continue
                if len(line) > 2_000_000:
                    raise RuntimeError("Headless event exceeded size limit")
                native_id, event = decode(engine, line)
                if is_agy and event and event["kind"] == "result" and not native_known:
                    raise RuntimeError(
                        event["text"]
                        if event.get("error")
                        else "Antigravity returned a result without acknowledging the prompt"
                    )
                try:
                    native = json.loads(line)
                except ValueError:
                    native = {}
                if isinstance(native, dict):
                    if is_agy and native.get("event") == "steer_ack":
                        with self._lock:
                            self._reconcile_steers(sid)
                        continue
                    if (
                        result_seen
                        and not draining
                        and native_id
                        and (
                            native.get("type") == "assistant"
                            or native.get("isReplay") is True
                            or (
                                native.get("type") == "system"
                                and native.get("subtype") == "status"
                                and native.get("status") == "requesting"
                            )
                            or (event and event.get("kind") == "text_start")
                        )
                    ):
                        callback_deadline = None
                        callback_running = True
                    if native_id and native.get("isReplay") is True:
                        with self._lock:
                            self._reconcile_steers(sid)
                        result_after_notification = False
                    if is_agy and native.get("event") == "init":
                        init = native.get("init")
                        native = init if isinstance(init, dict) else {}
                    message = native.get("message")
                    model = native.get("model") or (
                        message.get("model") if isinstance(message, dict) else None
                    )
                    if isinstance(model, str) and model:
                        effective = {**spec, "model": model}
                        if "effort" in native:
                            effective["effort"] = native["effort"]
                        encoded = json.dumps(effective)
                        if encoded != recorded_effective:
                            with self.store.connect() as db:
                                db.execute(
                                    "UPDATE sessions SET effective=? WHERE id=?", (encoded, sid)
                                )
                            recorded_effective = encoded
                if native_id:
                    if expected_native_id and native_id != expected_native_id:
                        raise RuntimeError("Native session identity changed")
                    if not native_known:
                        if native_id != expected_native_id:
                            with self.store.connect() as db:
                                db.execute(
                                    "UPDATE sessions SET native_id=? WHERE id=?", (native_id, sid)
                                )
                        native_known = True
                        with self._lock:
                            if self._session(sid)["activity"] == "working":
                                self._pickup(turn)
                                self._active_turns[sid] = (
                                    channel,
                                    native_id,
                                    native.get("turn_id"),
                                    turn,
                                )
                if event and native_known:
                    kind = event["kind"]
                    job_id = event.get("job_id")
                    if kind == "background_tasks_changed":
                        # Claude can complete one subagent run while children of
                        # that subagent are still live and can resume it.
                        current_jobs = set(event["job_ids"])
                        if live_jobs - current_jobs - notified_jobs:
                            result_after_notification = False
                        notified_jobs.intersection_update(current_jobs)
                        live_jobs = current_jobs
                        has_live_snapshot = True
                        background_seen |= bool(live_jobs)
                    elif kind == "job_started" and isinstance(job_id, str) and job_id:
                        with self.store.connect() as db:
                            recorded = db.execute(
                                "INSERT OR IGNORE INTO jobs VALUES (?,?,'active')", (sid, job_id)
                            ).rowcount
                        if not recorded:
                            continue
                        background_seen = True
                        pending_jobs.add(job_id)
                    elif kind == "job_finished":
                        if not isinstance(job_id, str):
                            continue
                        if job_id in live_jobs and event.get("status") in TERMINAL_JOB_STATES:
                            notified_jobs.add(job_id)
                            result_after_notification = False
                        if job_id not in pending_jobs:
                            continue
                        if event.get("status") in TERMINAL_JOB_STATES:
                            self._finish_job(sid, job_id)
                            pending_jobs.remove(job_id)
                            result_after_notification = False
                    final_result = kind == "result" and (not background_seen or needs_attention)
                    if final_result:
                        with self._lock:
                            if is_claude:
                                channel.finish()
                            self._reconcile_steers(sid)
                            self._active_turns.pop(sid, None)
                    if event.get("kind") == "update":
                        for part in event.get("parts", []):
                            if part.get("kind") == "output":
                                last_output = part.get("text", "")
                    if event.get("kind") == "result" and not event.get("text") and last_output:
                        event["text"] = last_output
                    if kind == "result":
                        callback_running = False
                        result_seen = True
                        result_after_notification = True
                        result_error = bool(event.get("error"))
                        last_result = event.get("text") or ""
                        last_output = ""
                        if not final_result:
                            event["provisional"] = True
                    if (
                        not final_result
                        and background_seen
                        and result_seen
                        and not pending_jobs
                        and not live_jobs
                        and not draining
                    ):
                        if result_after_notification or not has_live_snapshot:
                            self._drain_claude_input(sid, channel)
                            callback_deadline = None
                            draining = True
                        elif callback_deadline is None and not callback_running:
                            # The live set can briefly be empty before a child
                            # completion resumes its subagent. EOF can remove
                            # that callback before the CLI starts it.
                            callback_deadline = time.monotonic() + CALLBACK_START_GRACE
                    else:
                        callback_deadline = None
                    if kind == "result" and not final_result and not draining:
                        channel.continue_callbacks()
                    if kind != "background_tasks_changed":
                        self._event(turn, "assistant", event)
                    if any(part.get("kind") == "question" for part in event.get("parts", [])):
                        needs_attention = True
                    if final_result:
                        break
            else:
                if not native_known:
                    raise RuntimeError("Native session ID was not reported; launch needs attention")
                if not draining or pending_jobs or live_jobs or not result_after_notification:
                    raise RuntimeError("Headless process ended without a completion event")
                try:
                    exit_code = process.wait(timeout=2)
                except subprocess.TimeoutExpired as exc:
                    raise RuntimeError(
                        "Claude did not exit after closing its output stream"
                    ) from exc
                if exit_code:
                    raise RuntimeError(
                        "Claude exited unsuccessfully while finishing background work"
                    )
            terminate(process)
            self._end_jobs(turn, pending_jobs)
            self._finish(
                turn,
                "attention" if needs_attention else "failed" if result_error else "done",
                attention=needs_attention,
                reason="question" if needs_attention else None,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            if _journal_unavailable(exc):
                raise
            # A launch may have reached the engine before the worker failed.
            with self._lock:
                self._active_turns.pop(sid, None)
                if channel and is_claude:
                    channel.finish()
                self._reconcile_steers(sid)
            if process is not None:
                terminate(process)
            self._end_jobs(turn, pending_jobs)
            with self._lock, self.store.connect() as db:
                cancelled = db.execute(
                    "SELECT 1 FROM turns WHERE id=? AND state='cancelled'", (turn["id"],)
                ).fetchone()
            if not cancelled:
                detail = str(exc)
                if result_seen:
                    detail = (
                        "The worker lost contact with Claude's background work. Its outcome is unknown."
                        if pending_jobs or live_jobs
                        else "The worker lost contact with Claude before it returned the follow-up answer."
                    )
                    if last_result:
                        detail = f"{last_result}\n\n{detail}"
                self._event(turn, "assistant", {"kind": "result", "error": True, "text": detail})
                if result_seen and not needs_attention:
                    self._finish(turn, "failed", attention=False)
                else:
                    self._finish(turn, "attention", attention=True, reason="ambiguous")
        finally:
            try:
                if process is not None:
                    terminate(process)
            finally:
                if channel:
                    channel.close()
                if process is not None and process.stdout is not None:
                    process.stdout.close()
                with self._lock:
                    self._processes.pop(sid, None)
                    self._active_turns.pop(sid, None)
                    self._draining.discard(sid)
                    self._reconcile_steers(sid)
                self._wake.set()

    def _drain_claude_input(self, sid, channel):
        with self._lock:
            channel.close_input()
            self._draining.add(sid)
            self._active_turns.pop(sid, None)

    def _finish_job(self, sid, job_id):
        with self.store.connect() as db:
            db.execute(
                "UPDATE jobs SET state='finished' WHERE session_id=? AND id=?", (sid, job_id)
            )

    def _end_jobs(self, turn, jobs):
        for job_id in sorted(jobs):
            self._record_interrupted_job(turn, job_id)
            self._finish_job(turn["session_id"], job_id)

    def _record_interrupted_job(self, turn, job_id):
        self._event(
            turn,
            "assistant",
            {
                "kind": "job_finished",
                "job_id": job_id,
                "status": "interrupted",
                "outcome_unknown": True,
            },
        )

    def _codex_lines(self, codex, session, turn):
        codex.initialize()
        spec = json.loads(session["spec"])
        params = codex_thread_options(spec, session["path"])
        native_id = session["native_id"]
        if not params["model"]:
            effective = json.loads(session["effective"]) if session["effective"] else {}
            params["model"] = effective.get("model")
            if not params["model"]:
                available = codex.request("model/list", {"includeHidden": False})
                params["model"] = next(
                    (
                        model["model"]
                        for model in available.get("data", [])
                        if model.get("isDefault")
                    ),
                    None,
                )
        if native_id:
            params.update(threadId=native_id, excludeTurns=True)
        resumed = codex.request("thread/resume" if native_id else "thread/start", params)
        thread_id = resumed.get("thread", {}).get("id")
        if (
            not isinstance(thread_id, str)
            or not thread_id
            or (native_id and native_id != thread_id)
        ):
            raise RuntimeError("Codex did not return the expected thread identity")
        started = codex.request(
            "turn/start",
            {
                "threadId": thread_id,
                "clientUserMessageId": turn["message_id"],
                "input": text_input(turn["prompt"]),
            },
        )
        turn_id = started.get("turn", {}).get("id")
        if not isinstance(turn_id, str) or not turn_id:
            raise RuntimeError("Codex did not return a turn identity")
        yield json.dumps(
            {
                "type": "thread.started",
                "thread_id": thread_id,
                "turn_id": turn_id,
                "model": resumed.get("model"),
                "effort": resumed.get("reasoningEffort", spec["effort"]),
            }
        )
        images = []
        answer = ""
        for source in codex.notifications():
            event = codex_notification(source, thread_id, turn_id, resumed.get("model"))
            if not event:
                continue
            if event["type"] == "image.completed":
                image = generated_image(event["item"], thread_id)
                if image:
                    images.append(image)
                continue
            item = event.get("item", {})
            if item.get("type") == "agent_message" and item.get("text"):
                answer = item["text"]
            if images and event["type"] == "turn.completed":
                event["text"] = attach_images(answer, images, session["path"])
            elif images and event["type"] == "turn.failed":
                event["error_text"] = attach_images(
                    event["error_text"] or "Headless turn failed", images, session["path"]
                )
            yield json.dumps(event)

    def _has_picked_up(self, sid):
        with self.store.connect() as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM turns WHERE session_id=? AND pickup_seq IS NOT NULL", (sid,)
                ).fetchone()
            )

    def _pickup(self, turn):
        row = self._event(turn, "user", {"kind": "input", "text": turn["prompt"]})
        with self.store.connect() as db:
            db.execute(
                "UPDATE turns SET state='running',pickup_seq=? WHERE id=? AND state='launching'",
                (row["seq"], turn["id"]),
            )

    def _finish(self, turn, state, *, attention, reason=None):
        sid = turn["session_id"]
        with self.store.connect() as db:
            settled = db.execute(
                "UPDATE turns SET state=? WHERE id=? AND state NOT IN ('attention','cancelled')",
                (state, turn["id"]),
            ).rowcount
            if settled:
                db.execute(
                    "UPDATE sessions SET activity=?,attention_reason=? WHERE id=? AND state='active' "
                    "AND activity!='attention'",
                    ("attention" if attention else "idle", reason, sid),
                )
