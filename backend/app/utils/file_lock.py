"""Small cross-platform advisory file-lock helpers."""

from __future__ import annotations

import os
from typing import IO

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def lock_file(handle: IO, *, blocking: bool = True) -> None:
    """Acquire a one-byte exclusive lock on an already-open file."""
    if os.name == "nt":
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write("\0")
            handle.flush()
        handle.seek(0)
        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
        try:
            msvcrt.locking(handle.fileno(), mode, 1)
        except OSError as exc:
            if not blocking:
                raise BlockingIOError(str(exc)) from exc
            raise
        return

    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
    fcntl.flock(handle.fileno(), flags)


def unlock_file(handle: IO) -> None:
    """Release a lock acquired by :func:`lock_file`."""
    if os.name == "nt":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
