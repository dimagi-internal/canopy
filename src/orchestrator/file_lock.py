"""Exclusive, blocking lock on an open file, on POSIX and Windows.

`fcntl` exists only on POSIX, so a module-level `import fcntl` breaks every `canopy` command on
Windows (the CLI imports these modules at start-up). Use `lock_exclusive(fh)` instead.
"""
from __future__ import annotations

import contextlib
import os
import time

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt


@contextlib.contextmanager
def lock_exclusive(fh):
    """Hold an exclusive lock on `fh` until the block ends. Blocks until it is free."""
    if fcntl is not None:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
        return
    # Windows: lock the first byte. msvcrt's own LK_LOCK gives up after ~10 s, so retry the
    # non-blocking form until the lock is free.
    fd = fh.fileno()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            break
        except OSError:
            time.sleep(0.05)
    try:
        yield
    finally:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
