"""Configure an empty Conductor chat through its ordinary model picker."""

import time
from pathlib import Path

from .accessibility import AccessibilityRejected, _Composer
from .db import ConductorDB
from .models import MODELS, configuration


def _require_settings(session, desired):
    effort_key = {
        "claude": "claude_effort_level",
        "codex": "codex_thinking_level",
    }.get(desired["agent"])
    effort = desired.get("thinkingLevel")
    if effort and (not effort_key or session.get(effort_key) != effort):
        raise AccessibilityRejected("Select the requested effort in Conductor before sending")
    if (
        session.get("fast_mode") not in (False, True)
        or bool(session["fast_mode"]) != desired["fastMode"]
    ):
        raise AccessibilityRejected("Select the requested speed in Conductor before sending")


class _Picker(_Composer):
    def configure(self, target, label):
        self.open(*target)
        _, _, draft = self.view(*target)
        if draft:
            raise AccessibilityRejected("The Conductor composer contains an existing draft")

        area = self._area(*target)
        trigger = self._unique(
            area, "AXPopUpButton", lambda title: title.startswith("Change agent (")
        )
        title = self.attr(trigger, "AXTitle")
        if self._find(area, "AXMenu", lambda value: value == title):
            raise AccessibilityRejected("Close the open Conductor model picker before sending")
        self._press(target, area, trigger)
        menu = self._wait(
            lambda: self._one(self._find(self._area(*target), "AXMenu", lambda x: x == title))
        )
        matches = self._models(menu, label)
        if not matches:
            search = self._unique(menu, "AXTextField", lambda x: x == "Search models")
            if self._area(*target) != area or self.attr(search, "AXValue") != "":
                raise AccessibilityRejected("Conductor model search or selected chat changed")
            # Search results can contain similar labels; only select an exact model name.
            self.app.set(search, "AXValue", label)
            matches = self._wait(lambda: self._models(menu, label))
        self._press(target, area, self._one(matches))

    def _find(self, root, role, title_matches):
        if root is None:
            return []
        return [
            element
            for element in self.walk(root)
            if self.attr(element, "AXRole") == role
            and title_matches(self.attr(element, "AXTitle") or "")
        ]

    def _models(self, menu, label):
        return [
            item
            for item in self._find(menu, "AXMenuItem", bool)
            if any(
                self.attr(child, "AXRole") == "AXStaticText"
                and self.attr(child, "AXValue") == label
                for child in self.attr(item, "AXChildren") or []
            )
        ]

    @staticmethod
    def _one(matches):
        if len(matches) > 1:
            raise AccessibilityRejected("Conductor model picker is ambiguous")
        return matches[0] if matches else None

    def _unique(self, root, role, title_matches):
        match = self._one(self._find(root, role, title_matches))
        if match is None:
            raise AccessibilityRejected("Conductor model picker is unavailable")
        return match

    def _press(self, target, area, node):
        if node is None or self.attr(node, "AXEnabled") is not True or self._area(*target) != area:
            raise AccessibilityRejected("Conductor model picker or selected chat changed")
        self.press(node)

    @staticmethod
    def _wait(probe):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if result := probe():
                return result
            time.sleep(0.05)
        raise AccessibilityRejected("Conductor model picker did not expose the requested control")


def select_model(config, wid, sid, options):
    """Select in the caller's currently selected chat and verify the native row."""

    db = ConductorDB(config.conductor_db)
    desired, warning = configuration(options, config.model)

    def fresh_chat():
        row = db.session(sid)
        if (
            row["workspace_id"] != wid
            or row.get("closed_at")
            or row["status"] != "idle"
            or row.get("queue_paused_at")
            or db.has_user_messages(sid)
        ):
            raise AccessibilityRejected("Model selection requires an empty, idle Conductor chat")
        return row

    session = fresh_chat()
    if session["model"] == desired["model"] and session["agent_type"] == desired["agent"]:
        _require_settings(session, desired)
        return warning

    workspace = db.workspace(wid)
    path = workspace.get("workspace_path")
    repos = db.query("SELECT id FROM repos WHERE root_path = ?", (str(config.repo),))
    if (
        workspace["state"] != "ready"
        or workspace.get("hosting_server_url") not in (None, "", "/")
        or not path
        or not Path(path).resolve().is_relative_to(config.workspace_root.resolve())
        or len(repos) != 1
        or workspace.get("repository_id") != repos[0]["id"]
        or not workspace.get("project_id")
    ):
        raise AccessibilityRejected(
            "Conductor model selection requires a validated local workspace"
        )

    names = [name for name, value in MODELS.items() if value == desired["model"]]
    if len(names) != 1:
        raise AccessibilityRejected("No unique Conductor picker label for the requested model")
    _Picker().configure((workspace["project_id"], wid, sid), names[0])
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        session = fresh_chat()
        if session["model"] == desired["model"] and session["agent_type"] == desired["agent"]:
            _require_settings(session, desired)
            return warning
        time.sleep(0.05)
    raise AccessibilityRejected("Conductor did not save the selected model")
