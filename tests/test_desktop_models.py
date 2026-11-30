from types import SimpleNamespace

import pytest

from slack_conductor.conductor import desktop_models
from slack_conductor.conductor.accessibility import AccessibilityRejected


class FakeDB:
    def __init__(self, path):
        self.row = {
            "workspace_id": "workspace",
            "model": "opus-5-5-1m",
            "agent_type": "claude",
            "status": "idle",
            "claude_effort_level": "high",
            "codex_thinking_level": "high",
            "fast_mode": 0,
        }
        self.path = path

    def session(self, sid):
        assert sid == "session"
        return self.row

    def has_user_messages(self, sid):
        return False

    def workspace(self, wid):
        assert wid == "workspace"
        return {
            "state": "ready",
            "project_id": "project",
            "repository_id": "repo",
            "workspace_path": self.path.parent / "chat",
        }

    def query(self, sql, args):
        return [{"id": "repo"}]


@pytest.fixture
def config_and_db(tmp_path, monkeypatch):
    config = SimpleNamespace(
        conductor_db=tmp_path / "conductor.db",
        repo=tmp_path / "repo",
        workspace_root=tmp_path,
        model="Opus 5.5",
    )
    db = FakeDB(config.conductor_db)
    monkeypatch.setattr(desktop_models, "ConductorDB", lambda unused_path: db)
    return config, db


def _select(config, model, effort="high", fast=False):
    return desktop_models.select_model(
        config, "workspace", "session", {"model": model, "effort": effort, "fast": fast}
    )


def test_matching_model_uses_no_ui(config_and_db, monkeypatch):
    config, _ = config_and_db

    def unexpected():
        pytest.fail("Matching native configuration must leave the desktop alone")

    monkeypatch.setattr(desktop_models, "_Picker", unexpected)
    assert _select(config, "Opus 5.5") == ""
    with pytest.raises(AccessibilityRejected, match="requested effort"):
        _select(config, "Opus 5.5", effort="low")
    with pytest.raises(AccessibilityRejected, match="requested speed"):
        _select(config, "Opus 5.5", fast=True)


def test_selection_checks_target_and_durable_model(config_and_db, monkeypatch):
    config, db = config_and_db

    class Picker:
        def configure(self, target, label):
            assert target == ("project", "workspace", "session")
            assert label == "GPT-6.2 Sol"
            db.row.update(model="gpt-6.2-sol", agent_type="codex")

    monkeypatch.setattr(desktop_models, "_Picker", Picker)
    assert _select(config, "GPT-6.2 Sol") == ""


def test_model_change_requires_empty_chat(config_and_db, monkeypatch):
    config, db = config_and_db
    monkeypatch.setattr(db, "has_user_messages", lambda sid: True)
    with pytest.raises(AccessibilityRejected, match="requires an empty"):
        _select(config, "GPT-6.2 Sol")


def test_picker_matches_exact_visible_model_and_fails_on_duplicates():
    picker = object.__new__(desktop_models._Picker)
    favorite = {
        "AXRole": "AXMenuItem",
        "AXTitle": "Reorder Fable 5.1 High",
        "AXChildren": [{"AXRole": "AXStaticText", "AXValue": "Fable 5.1"}],
    }
    searched = {
        "AXRole": "AXMenuItem",
        "AXTitle": "Fable 5.2 Claude Code",
        "AXChildren": [{"AXRole": "AXStaticText", "AXValue": "Fable 5.2"}],
    }
    picker.attr = dict.get
    picker.walk = iter
    assert picker._models([favorite, searched], "Fable 5.2") == [searched]
    with pytest.raises(AccessibilityRejected, match="ambiguous"):
        picker._one(picker._models([favorite, searched, searched], "Fable 5.2"))
