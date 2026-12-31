"""One recorder per data folder, enforced by the operating system.

Capture used to decide whether another copy was recording by reading a heartbeat file.
That is wrong in both directions: two copies started together both see "nobody", and a
crash leaves a fresh heartbeat that blocks the next start. A lock held on an open file
has neither problem: only one process can have it, and the system releases it the
moment that process ends, however it ends. The file itself is never deleted and its
presence means nothing.

Leaf module: imports nothing from the package.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

LOCK_NAME = "capture.lock"
# The locked byte sits far past the recorded process id, because on Windows a locked
# range cannot be read by anyone else, and the id is there to be read.
_LOCK_AT = 1024


class AlreadyRecording(RuntimeError):
    """Another ThroughLog process is recording into this data folder."""

    def __init__(self, path: Path, pid: int | None) -> None:
        self.path, self.pid = path, pid
        who = f" (process {pid})" if pid else ""
        super().__init__(f"ThroughLog is already recording into {path.parent}{who}")


def try_lock(fd: int, at: int = _LOCK_AT) -> bool:
    """Lock the byte at ``at`` (elsewhere: the whole file) for as long as ``fd`` is open."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, at, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


class CaptureLock:
    def __init__(self, folder: str | Path, name: str = LOCK_NAME) -> None:
        self.path = Path(folder) / name
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self, *, wait_sec: float = 0.0) -> None:
        """Take the lock or raise :class:`AlreadyRecording`. `wait_sec` covers a
        restart, where the old copy may still be on its way out."""
        if self.held:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        deadline = time.monotonic() + wait_sec
        while not try_lock(fd):
            if time.monotonic() >= deadline:
                os.lseek(fd, 0, os.SEEK_SET)
                raw = os.read(fd, 20).strip()
                os.close(fd)
                raise AlreadyRecording(self.path, int(raw) if raw.isdigit() else None)
            time.sleep(0.1)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid():<20}".encode("ascii"))
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)                # closing the file is what releases it
