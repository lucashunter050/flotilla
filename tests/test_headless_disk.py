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
