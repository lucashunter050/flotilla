from types import SimpleNamespace

import pytest

from slack_conductor.headless.disk import DiskPressure, DiskReserve


@pytest.mark.parametrize(
    "available_blocks, available_inodes, total_inodes, blocked",
    [(5, 50, 100, True), (10, 4, 100, True), (10, 5, 100, False), (10, 0, 0, False)],
)
def test_disk_reserve_uses_unprivileged_free_blocks_and_inodes(
    tmp_path, monkeypatch, available_blocks, available_inodes, total_inodes, blocked
):
    disk = DiskReserve(
        SimpleNamespace(state_dir=tmp_path, headless_reserve_bytes=100, headless_reserve_inodes=5)
    )

    def statvfs(path):
        assert path == tmp_path
        return SimpleNamespace(
            f_bavail=available_blocks,
            f_frsize=10,
            f_favail=available_inodes,
            f_files=total_inodes,
        )

    monkeypatch.setattr("slack_conductor.headless.disk.os.statvfs", statvfs)
    if blocked:
        with pytest.raises(DiskPressure):
            disk.require(tmp_path / "new" / "worktree")
    else:
        disk.require(tmp_path / "new" / "worktree")


def test_agy_launch_uses_antigravity_disk_reserve(tmp_path, monkeypatch):
    engine_home = tmp_path / ".gemini" / "antigravity-cli"
    engine_home.mkdir(parents=True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    monkeypatch.setattr("slack_conductor.headless.disk.Path.home", lambda: tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    disk = DiskReserve(
        SimpleNamespace(state_dir=tmp_path, headless_reserve_bytes=100, headless_reserve_inodes=0)
    )
    monkeypatch.setattr(
        "slack_conductor.headless.disk.os.statvfs",
        lambda path: SimpleNamespace(
            f_bavail=0 if path == engine_home else 100,
            f_frsize=10,
            f_favail=0,
            f_files=0,
        ),
    )

    with pytest.raises(DiskPressure):
        disk.require_launch({"path": str(tmp_path), "engine": "agy"})
    disk.require_launch({"path": str(tmp_path), "engine": "codex"})
