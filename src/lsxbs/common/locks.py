# SPDX-License-Identifier: GPL-2.0-only
"""Advisory file locks shared by the LSX-BS processes (fcntl.flock; msvcrt on a Windows development machine)."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional

try:
    import fcntl
except ImportError:  # development on Windows only
    fcntl = None  # type: ignore[assignment]
    import msvcrt


class FileLock:
    """with FileLock(path, shared=True): ...   The lock ends with the process, also after a crash."""

    def __init__(self, path: Path, shared: bool = False):
        self.path = str(path)
        self.shared = shared
        self.fd: Optional[int] = None

    def try_acquire(self) -> bool:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o640)
        try:
            if fcntl is not None:
                fcntl.flock(fd, (fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            else:
                os.lseek(fd, 1 << 30, os.SEEK_SET)          # beyond the content, which stays readable
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def acquire(self, timeout: float = 300) -> None:
        end = time.monotonic() + timeout
        delay = 0.001
        while not self.try_acquire():
            if time.monotonic() > end:
                raise TimeoutError(f"cannot lock {self.path}")
            time.sleep(delay)
            delay = min(0.05, delay * 2)

    def release(self) -> None:
        fd, self.fd = self.fd, None
        if fd is not None:
            os.close(fd)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False
