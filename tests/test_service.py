import importlib.util
import plistlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from slack_conductor import service_manager as manager

spec = importlib.util.spec_from_file_location(
    "install_service", Path(__file__).resolve().parents[1] / "scripts/install_service.py"
)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


def test_unload_waits_for_launchd_to_remove_the_job(monkeypatch):
    results = iter([0, 0, 0, 113])
    commands, delays = [], []

    def run(*command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=next(results))

    monkeypatch.setattr(manager, "_run", run)
    monkeypatch.setattr(manager.time, "sleep", delays.append)
    installer.unload("gui/501")
    assert [command[1] for command in commands] == ["print", "bootout", "print", "print"]
    assert delays == [0.25]


def test_unload_stops_installation_if_old_job_never_exits(monkeypatch):
    ticks = iter([0, 26])
    monkeypatch.setattr(manager.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(manager, "_run", lambda *a, **kw: SimpleNamespace(returncode=0))
    with pytest.raises(RuntimeError, match="runtime was left unchanged"):
        installer.unload("gui/501")


def test_client_plist_and_runtime_config_contain_no_slack_credentials(tmp_path):
    runtime = tmp_path / "runtime"
    source = tmp_path / "config.toml"
    source.write_text(
        'mode = "client"\nremote_token_file = "/old/token"\n[models]\nsol = "GPT-6 Sol"\n'
    )
    settings = installer.runtime_config(source, runtime)
    assert 'mode = "client"' in settings
    assert f'remote_token_file = "{runtime / "remote.token"}"' in settings
    assert "/old/token" not in settings
    assert '[models]\nsol = "GPT-6 Sol"' in settings
    assert installer.plist(runtime, tmp_path)["ProgramArguments"][-1] == "client"


@pytest.mark.parametrize(
    ("adapter", "process_type"), [("conductor", "Background"), ("headless", "Interactive")]
)
def test_prepare_generates_launchagent_for_runtime(tmp_path, monkeypatch, adapter, process_type):
    source_root = tmp_path / "source"
    (source_root / "src").mkdir(parents=True)
    state = tmp_path / "state"
    state.mkdir()
    token = tmp_path / "remote.token"
    token.write_text("test-token")
    (tmp_path / "config.toml").write_text(
        f'runtime_adapter = "{adapter}"\nremote_token_file = "{token}"\n'
    )
    engine_dir = tmp_path / "node tools" / "bin"
    monkeypatch.setenv("PATH", f"{engine_dir}::relative:/usr/bin")
    monkeypatch.setattr(manager, "_run", lambda *args, **kwargs: None)

    candidate = manager._prepare(
        tmp_path, source_root, state, state / "runtime", state / "staging", "uv"
    )
    launchagent = plistlib.loads(candidate.read_bytes())
    assert launchagent["ProcessType"] == process_type
    path = launchagent["EnvironmentVariables"]["PATH"]
    if adapter == "headless":
        assert path.split(":") == [
            str(engine_dir),
            "/usr/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
    else:
        assert path == "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
