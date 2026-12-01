"""Disk pressure signals shared by the headless runtime and transport."""

from ..conductor.journal import Unconfirmed

DISK_WAIT_DETAIL = "waiting for disk space on the worker"


class DiskPressure(Unconfirmed):
    """The operation can be retried using its original command identity."""
