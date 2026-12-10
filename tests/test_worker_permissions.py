import pytest

from slack_conductor.config import Config
from slack_conductor.headless.engines import codex_thread_options, command
from slack_conductor.headless.permissions import within_policy
from slack_conductor.runtime import Unsupported


def test_external_boundary_requires_explicit_isolated_host(monkeypatch):
    monkeypatch.delenv("FLOTILLA_ISOLATED_WORKER", raising=False)
    config = Config(engine_permission_policy="external-sandbox")
    with pytest.raises(ValueError, match="isolated Linux"):
        command(config, "codex", None)
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("FLOTILLA_ISOLATED_WORKER", "1")
    assert command(config, "codex", None)[1:] == ["app-server", "--listen", "stdio://"]
    assert (
        codex_thread_options(
            {"permission_policy": "external-sandbox", "model": None, "effort": None}, "/work"
        )["sandbox"]
        == "danger-full-access"
    )
    assert "bypassPermissions" in command(config, "claude", "sid")


@pytest.mark.parametrize(
    "requested,configured",
    [("workspace-write", "read-only"), ("external-sandbox", "workspace-write")],
)
def test_remote_spec_cannot_broaden_worker_policy(monkeypatch, requested, configured):
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("FLOTILLA_ISOLATED_WORKER", "1")
    with pytest.raises(ValueError, match="exceeds"):
        within_policy(requested, configured)


def test_agy_workspace_write_uses_native_sandbox_on_mac(monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setenv("FLOTILLA_ISOLATED_WORKER", "1")
    config = Config(engine_permission_policy="workspace-write")
    assert command(config, "agy", None)[1:] == ["acp", "--sandbox", "--process-per-session"]
    with pytest.raises(Unsupported, match="workspace-write"):
        command(config, "agy", None, spec={"permission_policy": "read-only"})
    with pytest.raises(ValueError, match="isolated Linux"):
        command(config, "agy", None, spec={"permission_policy": "external-sandbox"})

    monkeypatch.setattr("sys.platform", "linux")
    with pytest.raises(Unsupported, match="workspace-write"):
        command(config, "agy", None)
    config.engine_permission_policy = "external-sandbox"
    assert command(config, "agy", None)[1:] == [
        "acp",
        "--process-per-session",
        "--dangerously-skip-permissions",
    ]
