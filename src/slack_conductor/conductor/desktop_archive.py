"""Archive the exact bound workspace through its own sidebar context menu."""

from ..runtime import Unsupported
from .ui_observation import workspace_links


def press_archive(workspace):
    from .inspector import Inspector, attr

    app = Inspector()
    if app.unattended():
        raise Unsupported("Unlock the Mac to close a Conductor workspace")
    app.connect()
    window = app.window()
    if window is None:
        raise Unsupported("Open the Conductor window and retry [close]")
    project = workspace.get("project_id") or workspace["repository_id"]
    wid = workspace["id"]
    target = f"tauri://localhost/project/{project}/workspace/{wid}"
    rows = [
        row
        for key, row in workspace_links(window)
        if key == wid and str(attr(row, "AXURL")) == target
    ]
    if len(rows) != 1:
        raise Unsupported("Show the workspace in the Conductor sidebar and retry [close]")
    if app.find(window, role="AXMenu") is not None:
        raise Unsupported("Dismiss the open Conductor menu and retry [close]")
    app.press(rows[0], "AXShowMenu")
    menu = app.wait(
        lambda: app.find(window, role="AXMenu"),
        Unsupported("Conductor did not show the workspace menu"),
    )
    item = app.find(menu, role="AXMenuItem", title="Archive")
    if item is None:
        item = app.find(menu, role="AXMenuItem", title="Archive ⌘⇧A")
    if item is None or not attr(item, "AXEnabled") or app.unattended():
        raise Unsupported("The workspace Archive action is unavailable in Conductor")
    # Keep the element from this menu. A subsequent menu must never supply the action.
    app.press(item)
