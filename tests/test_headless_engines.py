import json

import pytest

from slack_conductor.config import Config
from slack_conductor.headless.engines import (
    codex_notification,
    codex_thread_options,
    command,
    decode,
)


@pytest.mark.parametrize("first", [True, False])
def test_client_guidance_applies_to_fresh_and_resumed_claude(tmp_path, first):
    guidance = "Use a background wait.\nStop when requested."
    (tmp_path / "config.toml").write_text(
        f'runtime_adapter = "headless"\nstate_dir = {json.dumps(str(tmp_path))}\n'
        f"[client_guidance]\nclaude = {json.dumps(guidance)}\n"
    )
    config = Config.load(tmp_path)
    argv = command(config, "claude", "sid", first=first)
    assert argv[-4:] == ["--system-prompt-snapshot", "off", "--append-system-prompt", guidance]
    assert "--append-system-prompt" not in command(config, "codex", "sid", first=first)
    config.client_guidance["claude"] = ""
    assert command(config, "claude", "sid", first=first)[-2:] == ["--system-prompt-snapshot", "off"]
    assert "--system-prompt-snapshot" not in command(Config(), "claude", "sid", first=first)


def test_explicit_session_resume_and_permissions_are_preserved():
    config = Config(runtime_adapter="headless", engine_permission_policy="workspace-write")
    argv = command(config, "claude", "known-session", spec={"model": "chosen"})
    assert "known-session" in argv and "chosen" in argv
    assert "--last" not in argv
    assert not any("bypass" in arg or "skip-permissions" in arg for arg in argv)
    assert "acceptEdits" in command(config, "claude", "sid")
    assert command(config, "codex", "sid")[1:] == ["app-server", "--listen", "stdio://"]
    params = codex_thread_options(
        {"permission_policy": "workspace-write", "model": "chosen", "effort": "high"}, "/work"
    )
    assert params == {
        "sandbox": "workspace-write",
        "approvalPolicy": "never",
        "model": "chosen",
        "cwd": "/work",
        "config": {"model_reasoning_effort": "high"},
    }


def test_codex_completion_is_distinct_from_text_and_errors():
    _, output = decode(
        "codex",
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "answer"}}),
    )
    _, completed = decode("codex", '{"type":"turn.completed"}')
    _, failed = decode("codex", '{"type":"turn.failed"}')
    assert output["kind"] == "update"
    assert completed["kind"] == "result" and not completed.get("error")
    assert failed["error"]


def test_foreign_claude_output_and_thinking_do_not_leak():
    _, event = decode(
        "claude",
        json.dumps(
            {
                "type": "assistant",
                "parent_tool_use_id": "parent",
                "message": {"content": [{"type": "text", "text": "other agent secret"}]},
            }
        ),
    )
    assert event is None or "other agent secret" not in json.dumps(event)
    _, event = decode(
        "claude",
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "thinking", "thinking": "hidden reasoning"}]},
            }
        ),
    )
    assert "hidden reasoning" not in json.dumps(event)


def test_codex_model_error_is_actionable_and_omits_untrusted_details():
    raw = {
        "method": "turn/completed",
        "params": {
            "threadId": "thread",
            "turn": {
                "id": "turn",
                "status": "failed",
                "error": {"message": "Model is not supported by this account. sensitive details"},
            },
        },
    }
    notification = codex_notification(raw, "thread", "turn", "example-model")
    _, result = decode("codex", json.dumps(notification))
    assert result["error"]
    assert "example-model is unavailable" in result["text"]
    assert "sensitive details" not in result["text"]


def test_codex_image_links_preserve_caption_and_exclude_other_files(tmp_path, monkeypatch):
    from slack_conductor.headless.codex_images import attach_images, generated_image

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    folder = tmp_path / "generated_images" / "thread"
    folder.mkdir(parents=True)
    cover = folder / "cover.png"
    cover.touch()
    caption = f"Both figures on deck.\n\n![Cover]({cover.as_uri()})"
    assert attach_images(caption, [cover, cover], tmp_path) == caption
    outside = tmp_path / "private"
    outside.touch()
    (folder / "link.png").symlink_to(outside)
    for path in (outside, folder / "link.png"):
        assert generated_image({"savedPath": str(path)}, "thread") is None
    assert generated_image({"savedPath": str(cover)}, "../thread") is None


def test_agy_reports_native_authentication_failure():
    native_id, event = decode(
        "agy",
        json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "",
                    "status": "ERROR",
                    "error": "authentication failed or timed out",
                },
            }
        ),
    )
    assert native_id is None
    assert event == {
        "kind": "result",
        "error": True,
        "text": "Antigravity requires the worker to sign in.",
    }
