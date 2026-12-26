"""File writes for settings and backups that may contain credentials."""
from __future__ import annotations

import os
import shutil
import time


def private_opener(path: str, flags: int) -> int:
    """Create files owner-only and tighten existing files before writing."""
    fd = os.open(path, flags & ~os.O_TRUNC, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        if flags & os.O_TRUNC:
            os.ftruncate(fd, 0)
        return fd
    except BaseException:
        os.close(fd)
        raise


def private_backup(source: str, destination: str) -> str:
    """Copy credentials without inheriting a permissive source mode."""
    with open(source, "rb") as src:
        try:
            target = open(destination, "xb", opener=private_opener)
        except FileExistsError:
            # Two writes in the same second must keep both backups.
            destination = f"{destination}.{time.time_ns()}"
            target = open(destination, "xb", opener=private_opener)
        with target:
            shutil.copyfileobj(src, target)
    return destination
