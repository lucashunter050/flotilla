import pytest

from slack_conductor.conductor import process


def test_process_probe_refreshes_after_app_exits_without_appkit_notifications(monkeypatch):
    monkeypatch.setattr(process, "_cached", "11:old")
    monkeypatch.setattr(process, "_checked", 99)
    monkeypatch.setattr(process.time, "monotonic", lambda: 100)

    def kill(pid, signal):
        if pid == 11:
            raise ProcessLookupError()

    monkeypatch.setattr(process.os, "kill", kill)
    commands = []

    def output(args, **kwargs):
        commands.append(args)
        return " 22 Thu Sep 10 21:53:00 2026 /Applications/Conductor.app/Contents/MacOS/conductor\n"

    monkeypatch.setattr(process.subprocess, "check_output", output)
    assert process.incarnation() == "22:Thu Sep 10 21:53:00 2026"
    assert commands == [["/bin/ps", "-axo", "pid=,lstart=,comm="]]


def test_process_identity_changes_when_pid_is_reused(monkeypatch):
    monkeypatch.setattr(process, "_cached", "22:old")
    monkeypatch.setattr(process, "_checked", 0)
    monkeypatch.setattr(process.os, "kill", lambda *_: None)
    monkeypatch.setattr(
        process.subprocess,
        "check_output",
        lambda *a, **kw: (
            "22 Fri Sep 11 01:00:00 2026 /Applications/Conductor.app/Contents/MacOS/conductor\n"
        ),
    )
    assert process.incarnation() == "22:Fri Sep 11 01:00:00 2026"


def test_stalled_process_probe_keeps_live_identity_and_backs_off(monkeypatch):
    monkeypatch.setattr(process, "_cached", "22:Thu Sep 10 21:53:00 2026")
    monkeypatch.setattr(process, "_checked", 0)
    monkeypatch.setattr(process.time, "monotonic", lambda: 100)
    monkeypatch.setattr(process.os, "kill", lambda *_: None)
    probes = []

    def stall(args, **kwargs):
        probes.append(args)
        raise process.subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(process.subprocess, "check_output", stall)
    assert process.incarnation() == "22:Thu Sep 10 21:53:00 2026"
    assert process.incarnation() == "22:Thu Sep 10 21:53:00 2026"
    assert len(probes) == 1


def test_cached_process_probe_is_targeted_and_bounded(monkeypatch):
    monkeypatch.setattr(process, "_cached", "22:Thu Sep 10 21:53:00 2026")
    monkeypatch.setattr(process, "_checked", 0)
    monkeypatch.setattr(process.time, "monotonic", lambda: 100)
    monkeypatch.setattr(process.os, "kill", lambda *_: None)

    def output(args, **kwargs):
        assert args == ["/bin/ps", "-p", "22", "-o", "pid=,lstart=,comm="]
        assert kwargs["timeout"] == 0.25
        raise process.subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(process.subprocess, "check_output", output)
    assert process.incarnation() == "22:Thu Sep 10 21:53:00 2026"


def test_successful_slow_probe_does_not_immediately_probe_again(monkeypatch):
    monkeypatch.setattr(process, "_cached", None)
    monkeypatch.setattr(process, "_checked", 0)
    now = [100]
    monkeypatch.setattr(process.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(process.os, "kill", lambda *_: None)
    calls = []

    def output(*args, **kwargs):
        calls.append(args)
        now[0] += 2
        return "22 Thu Sep 10 21:53:00 2026 /Applications/Conductor.app/Contents/MacOS/conductor\n"

    monkeypatch.setattr(process.subprocess, "check_output", output)
    assert process.incarnation() == process.incarnation()
    assert len(calls) == 1


def test_exit_during_targeted_probe_invalidates_identity_then_rediscovers(monkeypatch):
    monkeypatch.setattr(process, "_cached", "22:old")
    monkeypatch.setattr(process, "_checked", 0)
    monkeypatch.setattr(process.time, "monotonic", lambda: 100)
    monkeypatch.setattr(process.os, "kill", lambda *_: None)

    def output(args, **kwargs):
        if "-p" in args:
            raise process.subprocess.CalledProcessError(1, args)
        return "23 Thu Sep 10 21:53:00 2026 /Applications/Conductor.app/Contents/MacOS/conductor\n"

    monkeypatch.setattr(process.subprocess, "check_output", output)
    assert process.incarnation() is None
    assert process.incarnation() == "23:Thu Sep 10 21:53:00 2026"


def inspector_module(monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    for name in ("ApplicationServices", "Quartz"):
        monkeypatch.setitem(sys.modules, name, SimpleNamespace())
    spec = importlib.util.spec_from_file_location(
        "slack_conductor.conductor._test_inspector",
        Path(process.__file__).with_name("inspector.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_console_search_reaches_prompt_before_large_log(monkeypatch):
    module = inspector_module(monkeypatch)
    prompt = {"AXRole": "AXTextArea", "AXDescription": "Console prompt"}
    rows = [{"AXChildren": [{"AXRole": "AXStaticText"}]} for _ in range(7000)]
    root = {"AXChildren": [{"AXChildren": rows}, {"AXChildren": [prompt]}]}
    monkeypatch.setattr(module, "attr", lambda node, key: node.get(key))
    ax = module.Inspector()
    assert ax.find(root, role="AXTextArea", description="Console prompt") is prompt
    prompt["AXChildren"] = [{"AXRole": "AXStaticText", "AXValue": "unsent command"}]
    assert module.Inspector.draft(prompt) == "unsent command"


@pytest.mark.parametrize("set_error", [0, -25205])
def test_connect_requests_renderer_accessibility_for_conductor(monkeypatch, set_error):
    module = inspector_module(monkeypatch)
    ax = module.Inspector()
    app = object()
    requests = []
    monkeypatch.setattr(module, "incarnation", lambda: "23:running")
    monkeypatch.setattr(module.AX, "AXIsProcessTrusted", lambda: True, raising=False)

    def create_application(pid):
        assert pid == 23
        return app

    def set_attribute(element, name, value):
        requests.append((element, name, value))
        return set_error

    monkeypatch.setattr(
        module.AX, "AXUIElementCreateApplication", create_application, raising=False
    )
    monkeypatch.setattr(module.AX, "AXUIElementSetAttributeValue", set_attribute, raising=False)

    ax.connect()

    assert ax.app is app
    assert requests == [(app, "AXManualAccessibility", True)]


def test_offscreen_ax_window_still_switches_and_restores_aerospace(monkeypatch):
    from types import SimpleNamespace

    module = inspector_module(monkeypatch)
    ax = module.Inspector()
    monkeypatch.setattr(ax, "connect", lambda: None)
    monkeypatch.setattr(ax, "window", lambda: object())
    monkeypatch.setattr(module.shutil, "which", lambda _: "aerospace")
    commands, focused = [], ["5"]

    def run(args, **kwargs):
        commands.append(args)
        if args[1] == "workspace":
            focused[0] = args[2]
        return SimpleNamespace(returncode=0, stdout="1\n")

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module.subprocess, "check_output", lambda *a, **kw: focused[0])
    with ax.reachable():
        assert focused[0] == "1"
    assert focused[0] == "5"
    assert commands[0][1:4] == ["list-windows", "--monitor", "all"]


def test_console_controls_target_chromium_prompt_without_touching_composer(monkeypatch):
    module = inspector_module(monkeypatch)
    prompt = {"AXRole": "AXTextArea", "AXTitle": "Console prompt", "AXValue": "unsent command"}
    tab = {"AXRole": "AXRadioButton", "AXTitle": "Console"}
    composer = {"AXRole": "AXTextArea", "AXTitle": "Add a follow up"}
    root = {"AXChildren": [composer, tab, prompt]}
    monkeypatch.setattr(module, "attr", lambda node, key: node.get(key))
    ax = module.Inspector()
    monkeypatch.setattr(ax, "window", lambda: root)
    assert ax.console_prompt() is prompt
    assert ax.console_tab() is tab
    assert ax.draft(prompt) == "unsent command"
    root["AXChildren"] = [composer]
    assert ax.console_prompt() is None
    assert ax.console_tab() is None


@pytest.mark.parametrize("already_exposed", [False, True])
def test_renderer_accessibility_is_requested_only_when_needed(monkeypatch, already_exposed):
    module = inspector_module(monkeypatch)
    ax = module.Inspector()
    ax.app = object()
    renderer = {"AXRole": "AXWebArea"}
    root = {"AXChildren": [renderer] if already_exposed else []}
    monkeypatch.setattr(ax, "window", lambda: root)
    monkeypatch.setattr(module, "attr", lambda node, key: node.get(key))
    calls = []

    def set_attribute(app, attribute, value):
        calls.append((app, attribute, value))
        root["AXChildren"].append(renderer)

    monkeypatch.setattr(ax, "set", set_attribute)
    ax.expose_renderer(RuntimeError("renderer unavailable"))
    assert calls == ([] if already_exposed else [(ax.app, "AXManualAccessibility", True)])


def test_close_console_only_closes_devtools(monkeypatch):
    module = inspector_module(monkeypatch)
    close = {"AXRole": "AXButton", "AXTitle": "Close"}
    unrelated_close = {"AXRole": "AXButton", "AXTitle": "Close"}
    devtools = {"AXRole": "AXWebArea", "AXTitle": "DevTools", "AXChildren": [close]}
    root = {"AXChildren": [unrelated_close, devtools]}
    monkeypatch.setattr(module, "attr", lambda node, key: node.get(key))
    ax = module.Inspector()
    monkeypatch.setattr(ax, "window", lambda: root)
    pressed = []
    monkeypatch.setattr(ax, "press", pressed.append)
    ax.close_console()
    assert pressed == [close]
    root["AXChildren"] = [unrelated_close]
    ax.close_console()
    assert pressed == [close]


def test_new_app_does_not_inherit_failed_attachment_backoff(monkeypatch):
    import sys
    from types import SimpleNamespace

    from slack_conductor.conductor import attachment

    now, attempts = [0], []
    monkeypatch.setitem(
        sys.modules,
        "slack_conductor.conductor.inspector",
        SimpleNamespace(
            Inspector=SimpleNamespace(focused_pid=lambda: 999, unattended=lambda: False)
        ),
    )
    monkeypatch.setattr(attachment.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(attachment, "incarnation", lambda: "1:old" if now[0] == 0 else "2:new")

    def fail(*args):
        attempts.append(now[0])
        raise RuntimeError("not ready")

    monkeypatch.setattr(attachment, "attach", fail)
    worker = attachment.Attachment(SimpleNamespace(online=lambda: False, expects=lambda _: False))
    worker.stop = SimpleNamespace(
        is_set=lambda: now[0] >= 3,
        wait=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    worker.run()
    assert attempts == [0, 1]


def attachment_attempts(
    monkeypatch,
    online,
    unattended=lambda t: False,
    inherited=False,
    tick=lambda t: 1,
    until=10,
    probe=lambda: "1:app",
    focused=lambda t: 1,
    fails=False,
    failure=None,
):
    import sys
    from types import SimpleNamespace

    from slack_conductor.conductor import attachment

    now, attempts = [0], []
    monkeypatch.setitem(
        sys.modules,
        "slack_conductor.conductor.inspector",
        SimpleNamespace(
            Inspector=SimpleNamespace(
                focused_pid=lambda: focused(now[0]), unattended=lambda: unattended(now[0])
            )
        ),
    )
    monkeypatch.setattr(attachment.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(attachment, "incarnation", probe)

    def attach(*args):
        attempts.append(now[0])
        if failure:
            failure(now[0])
        if fails:
            raise RuntimeError("not ready")

    monkeypatch.setattr(attachment, "attach", attach)
    worker = attachment.Attachment(
        SimpleNamespace(online=lambda: online(now[0]), expects=lambda _: inherited)
    )
    worker.stop = SimpleNamespace(
        is_set=lambda: now[0] >= until,
        wait=lambda seconds: now.__setitem__(0, now[0] + tick(now[0])),
    )
    worker.run()
    return attempts


def test_wedged_frontend_reattaches_only_after_the_grace_period(monkeypatch):
    from slack_conductor.conductor import attachment

    # Re-attaching before the frontend releases itself foregrounds Conductor to
    # replace a frontend that was only stalled: the focus-stealing loop this guards.
    assert attachment.REATTACH_GRACE >= attachment.FRONTEND_RELEASE
    monkeypatch.setattr(attachment, "REATTACH_GRACE", 3)
    # Serving until t=1, then silent: a stalled machine freezes the frontend and
    # the daemon together, so foregrounding the app has to wait out the recovery.
    assert attachment_attempts(monkeypatch, lambda t: t < 1)[0] == 4


def test_a_stalled_machine_does_not_spend_the_grace_period(monkeypatch):
    from slack_conductor.conductor import attachment

    monkeypatch.setattr(attachment, "REATTACH_GRACE", 5)
    # Silent from t=1, frozen from t=3 to t=23: the frontend was frozen too, so it
    # still gets a full grace of running time to find the daemon again.
    attempts = attachment_attempts(
        monkeypatch, lambda t: t < 1, tick=lambda t: 20 if t == 3 else 1, until=40
    )
    assert attempts[0] == 28


def test_minute_spaced_background_heartbeats_do_not_open_devtools(monkeypatch):
    attempts = attachment_attempts(monkeypatch, lambda t: t % 62 < 5, until=250)
    assert attempts == []


def test_frontend_that_never_served_attaches_without_waiting(monkeypatch):
    assert attachment_attempts(monkeypatch, lambda t: False)[0] == 0


def test_restarted_daemon_adopts_the_frontend_it_inherited(monkeypatch, caplog):
    import logging

    from slack_conductor.conductor import attachment

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(attachment, "REATTACH_GRACE", 5)
    # The frontend finds the daemon again two seconds in: no bootstrap at all.
    assert attachment_attempts(monkeypatch, lambda t: t >= 2, inherited=True) == []
    assert "Conductor native frontend adopted" in caplog.text
    # A frontend that died with its page is replaced once the grace has run out.
    assert attachment_attempts(monkeypatch, lambda t: False, inherited=True)[0] == 5


def test_focus_is_handed_back_even_when_the_machine_is_slow(monkeypatch, caplog):
    import subprocess
    from types import SimpleNamespace

    from slack_conductor.conductor import attachment

    calls = []

    def activate(pid, only_if, timeout):
        calls.append((pid, only_if, timeout))
        if len(calls) < 3:
            raise subprocess.TimeoutExpired("osascript", timeout)

    inspector = SimpleNamespace(activate=activate, focused_pid=lambda: 7)
    attachment.restore(inspector, 7, 9)
    assert calls == [(7, 9, 15)] * 3
    assert caplog.text.count("Handing focus back to PID 7 timed out") == 2

    calls.clear()
    inspector.activate = lambda *a, **kw: calls.append(a)
    attachment.restore(inspector, 9, 9)
    assert calls == []


def test_bootstrap_goes_ahead_when_the_foreground_app_is_unknown(monkeypatch, caplog):
    import sys
    from types import SimpleNamespace

    from slack_conductor.conductor import attachment

    activated = []

    class Inspector:
        pid = 9
        focused_pid = staticmethod(lambda: None)
        activate = staticmethod(lambda *a, **kw: activated.append(a))

    monkeypatch.setitem(
        sys.modules, "slack_conductor.conductor.inspector", SimpleNamespace(Inspector=Inspector)
    )
    attached = []
    monkeypatch.setattr(attachment, "_attach", lambda *a: attached.append(a))
    attachment.attach(SimpleNamespace(online=lambda: False))
    assert len(attached) == 1
    assert activated == []
    assert "Conductor will stay in front" in caplog.text


def test_resumed_heartbeat_skips_ui_after_focus_probe(monkeypatch):
    import sys
    from types import SimpleNamespace

    from slack_conductor.conductor import attachment

    module = inspector_module(monkeypatch)
    monkeypatch.setitem(sys.modules, "slack_conductor.conductor.inspector", module)
    monkeypatch.setattr(module.Inspector, "focused_pid", lambda: 9)
    monkeypatch.setattr(attachment, "_attach", lambda *args: pytest.fail("unexpected UI access"))
    attachment.attach(SimpleNamespace(online=lambda: True))


@pytest.mark.parametrize("already_open", [False, True])
def test_missing_console_prompt_closes_only_the_sidebar_we_opened(monkeypatch, already_open):
    import sys
    from contextlib import nullcontext
    from types import SimpleNamespace

    from slack_conductor.conductor import attachment

    module = inspector_module(monkeypatch)
    monkeypatch.setitem(sys.modules, "slack_conductor.conductor.inspector", module)
    monkeypatch.setattr(module.Inspector, "activate", lambda pid: None)
    monkeypatch.setattr(module, "attr", lambda node, key: node.get(key))
    monkeypatch.setattr(attachment.time, "sleep", lambda seconds: None)
    menu = {"AXTitle": "Open Debug Tools"}
    actions = []

    def wait(predicate, error, timeout):
        raise error

    ax = SimpleNamespace(
        reachable=nullcontext,
        pid=1,
        incarnation="1:app",
        app={"AXMenuBar": menu},
        expose_renderer=lambda _: actions.append("renderer"),
        console_prompt=lambda: None,
        devtools=lambda: object() if already_open else None,
        press=lambda _: actions.append("open"),
        console_tab=lambda: None,
        wait=wait,
        close_console=lambda: actions.append("close"),
    )
    with pytest.raises(attachment.InspectorUnavailable, match="Inspector console unavailable"):
        attachment._attach(SimpleNamespace(online=lambda: False), ax)
    assert actions == (["renderer"] if already_open else ["renderer", "open", "close"])


def test_missing_console_retries_once_after_launching_conductor(monkeypatch):
    from slack_conductor.conductor import attachment

    current = [None]

    def fail(t):
        current[0] = "1:app"
        raise attachment.InspectorUnavailable("Inspector console unavailable", current[0])

    attempts = attachment_attempts(
        monkeypatch, lambda t: False, probe=lambda: current[0], failure=fail, until=400
    )
    assert attempts == [0, 60]


def test_interface_failure_stops_ui_until_a_new_app_even_if_heartbeat_returns(monkeypatch):
    from slack_conductor.conductor import attachment

    current = ["1:app"]

    def fail(t):
        if t == 0:
            raise attachment.InterfaceChanged("Conductor interface changed", current[0])

    def tick(t):
        if t == 200:
            current[0] = None
        if t == 210:
            current[0] = "2:app"
        return 1

    attempts = attachment_attempts(
        monkeypatch,
        lambda t: 100 <= t < 110,
        tick=tick,
        probe=lambda: current[0],
        failure=fail,
        until=250,
    )
    assert attempts == [0, 211]


def test_frontmost_probe_timeout_reads_as_unknown(monkeypatch):
    module = inspector_module(monkeypatch)

    def stall(args, **kwargs):
        raise module.subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(module.subprocess, "run", stall)
    assert module.Inspector.focused_pid() is None


def test_attachment_worker_survives_a_failed_probe(monkeypatch, caplog):
    probes = []

    def probe():
        probes.append(1)
        if len(probes) == 1:
            raise OSError("fork failed")
        return "1:app"

    attempts = attachment_attempts(monkeypatch, lambda t: False, probe=probe)
    assert attempts[0] == 1
    assert "Conductor attachment check failed" in caplog.text


def test_failed_bootstrap_is_retried_without_waiting_for_conductor_to_be_selected(monkeypatch):
    # Another app stays in front throughout: the bridge still comes back.
    attempts = attachment_attempts(
        monkeypatch, lambda t: False, focused=lambda t: 2, fails=True, until=800
    )
    assert attempts == [0, 60, 180, 480, 780]


def test_selecting_conductor_retries_every_minute(monkeypatch):
    selected = attachment_attempts(
        monkeypatch, lambda t: False, focused=lambda t: 1 if t >= 200 else 2, fails=True, until=330
    )
    assert selected == [0, 60, 180, 240, 300]


def test_locked_screen_defers_ui_until_unlock_and_allows_heartbeat_recovery(monkeypatch):
    def locked(t):
        return t < 135

    assert attachment_attempts(
        monkeypatch,
        lambda t: False,
        unattended=locked,
        until=136,
    ) == [135]
    assert (
        attachment_attempts(
            monkeypatch, lambda t: t >= 150, unattended=locked, inherited=True, until=250
        )
        == []
    )


def test_repeated_stalls_cannot_postpone_the_bootstrap_forever(monkeypatch):
    from slack_conductor.conductor import attachment

    monkeypatch.setattr(attachment, "REATTACH_GRACE", 30)
    monkeypatch.setattr(attachment, "SILENCE_LIMIT", 100)
    # First heard silent at t=10 and stalling on every tick, so the grace never completes.
    attempts = attachment_attempts(monkeypatch, lambda t: t < 1, tick=lambda t: 10, until=200)
    assert attempts[0] == 110


def test_lock_state_is_read_from_the_login_session(monkeypatch):
    from types import SimpleNamespace

    module = inspector_module(monkeypatch)
    session = {"kCGSSessionOnConsoleKey": True}
    asleep = [0]
    monkeypatch.setattr(
        module,
        "Quartz",
        SimpleNamespace(
            CGSessionCopyCurrentDictionary=lambda: session,
            CGMainDisplayID=lambda: 1,
            CGDisplayIsAsleep=lambda _: asleep[0],
        ),
    )
    assert not module.Inspector.unattended()
    asleep[0] = 1
    assert module.Inspector.unattended()
    asleep[0] = 0
    session["CGSSessionScreenIsLocked"] = True
    assert module.Inspector.unattended()
    session = {"kCGSSessionOnConsoleKey": False}
    assert module.Inspector.unattended()
    session = None
    assert module.Inspector.unattended()


def test_failed_bootstrap_reports_how_far_it_got(tmp_path, monkeypatch):
    from http.client import HTTPConnection
    from urllib.parse import urlparse

    from slack_conductor.conductor import attachment
    from slack_conductor.conductor.transport import Transport

    module = inspector_module(monkeypatch)
    monkeypatch.setattr(module.time, "monotonic", iter([0, 0, 1]).__next__)
    with pytest.raises(RuntimeError, match="^computed late$"):
        module.Inspector.wait(lambda: False, lambda: "computed late", 1)

    transport = Transport(tmp_path, lambda _: True)
    transport.start()
    try:
        config = transport.attach("app")
        transport.bootstrap = "void 0"
        assert "console bootstrap did not report back" in attachment.bootstrap_progress(transport)
        url = urlparse(config["base"])
        connection = HTTPConnection(url.hostname, url.port, timeout=2)
        try:
            connection.request("GET", url.path + "/bootstrap?generation=" + config["generation"])
            assert connection.getresponse().read() == b"void 0"
        finally:
            connection.close()
        assert "never reported back" in attachment.bootstrap_progress(transport)
        transport.heartbeat = {"ready": False, "stage": "bootstrap"}
        assert "did not initialize" in attachment.bootstrap_progress(transport)
        transport.heartbeat = {"ready": True}
        assert "heartbeats stopped" in attachment.bootstrap_progress(transport)
        transport.attach("app")
        assert "console bootstrap did not report back" in attachment.bootstrap_progress(transport)
    finally:
        transport.close()


def test_own_bootstrap_draft_is_reclaimed_but_typed_input_is_not():
    from slack_conductor.conductor import attachment

    snippet = attachment.bootstrap_snippet("void 0;")
    assert attachment.own_draft(snippet)
    # Highlighted spans can change whitespace in the accessible draft.
    assert attachment.own_draft(snippet.replace("native bridge", "native  bridge"))
    assert not attachment.own_draft("await workspace.getWorkspaces()")
    assert not attachment.own_draft("")


def test_release_window_reaches_the_frontend_under_the_name_it_reads():
    from pathlib import Path

    from slack_conductor.conductor import attachment

    source = Path(attachment.__file__).with_name("frontend.js").read_text()
    # Renaming either side leaves config.release undefined, which compares false and
    # would keep a frontend the daemon abandoned patched over the composer forever.
    assert "config.release" in source
    assert attachment.frontend_config({})["release"] == attachment.FRONTEND_RELEASE * 1000


def test_bootstrap_executes_source_without_csp_blocked_eval(tmp_path):
    import json
    import subprocess

    from slack_conductor.conductor import attachment

    script = tmp_path / "bootstrap.cjs"
    # Model a console where string compilation is disabled by CSP, and verify that
    # the previous bridge detaches before the replacement starts.
    script.write_text(
        "const vm = require('node:vm');\n"
        "const calls = [];\n"
        "vm.runInNewContext("
        + json.dumps(attachment.bootstrap_snippet("calls.push('started');"))
        + ", {calls, window: {__flotilla: {detach() {calls.push('detached')}}}}, "
        "{contextCodeGeneration: {strings: false, wasm: false}});\n"
        "require('node:assert/strict').deepEqual(calls, ['detached', 'started']);\n"
    )
    subprocess.run(["node", str(script)], check=True, capture_output=True, text=True)
