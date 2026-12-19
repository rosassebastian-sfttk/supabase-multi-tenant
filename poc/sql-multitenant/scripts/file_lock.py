"""Portable file locking shim (Unix fcntl / Windows msvcrt)."""

from __future__ import annotations

import platform
import time

if platform.system() == "Windows":
    import msvcrt

    LOCK_EX = 1
    LOCK_SH = 2
    LOCK_UN = 3

    def flock(fd: int, operation: int) -> None:
        """Advisory lock on a file descriptor.

        On Windows this locks the first byte of the file; shared locks are
        treated the same as exclusive locks because msvcrt.locking does not
        distinguish them.
        """
        if operation == LOCK_UN:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return

        # Spin on a non-blocking lock until we acquire it. msvcrt.locking
        # raises OSError when the lock is already held.
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                time.sleep(0.05)

else:
    import fcntl

    LOCK_EX = fcntl.LOCK_EX
    LOCK_SH = fcntl.LOCK_SH
    LOCK_UN = fcntl.LOCK_UN

    def flock(fd: int, operation: int) -> None:
        fcntl.flock(fd, operation)
