"""Events the database could not take, until it can.

One small file beside the database, ``data/throughlog.db.waiting``: one event per line, as
it came out of the privacy gate. ``store.Database`` is the only one that adds to it and
that moves its events into the database once that works again. In between, everything that
reads or removes captured data has to know about it; ``store.py`` offers them that.

Several programs may record at the same moment, so every change is made under a lock the
operating system holds on the file. The lock ends with the program, however it ends. For
the same reason the file is emptied and not deleted: on Windows an open file cannot be
deleted, and between closing it and deleting it another program could add an event. An
empty file means nothing is waiting.

A line is confirmed only when it is on the disk. One that did not fit is taken off again,
so a full disk leaves no half line for the next event to run into.
"""

from __future__ import annotations

import os
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from throughlog.lock import try_lock

WAIT_SEC = 2.0                      # how long another program may keep the file
# Far past any content: on Windows nobody else can read a locked part of a file.
_LOCK_AT = 0x7FFF0000
_BLANK = b" \t\r\n\x00"             # as in ``store``: a power cut can leave zeros


def split(data: bytes) -> list[bytes]:
    return [raw for line in data.split(b"\n") if (raw := line.strip(_BLANK))]


class Batch:
    """What was waiting. ``keep`` gets the lines that must go on waiting."""

    def __init__(self, lines: list[bytes]) -> None:
        self.lines = lines
        self.keep: list[bytes] = []


class Waiting:
    """Raises ``OSError`` when the file cannot be used; then it still holds what it held."""

    def __init__(self, path: str | Path, *, wait_sec: float = WAIT_SEC) -> None:
        self.path = Path(path)
        self.wait_sec = wait_sec

    def size(self) -> int:
        """Bytes in the file. One that cannot be looked at counts as holding something."""
        try:
            return self.path.stat().st_size
        except FileNotFoundError:
            return 0
        except OSError:
            return 1

    def lines(self) -> list[bytes]:
        """Without the lock, so a page never holds up capture."""
        try:
            return split(self.path.read_bytes())
        except FileNotFoundError:
            return []

    @contextmanager
    def _open(self) -> Iterator[int]:
        """The file, which has to exist, locked."""
        fd = os.open(self.path, os.O_RDWR | getattr(os, "O_BINARY", 0))
        try:
            deadline = time.monotonic() + self.wait_sec
            while not try_lock(fd, _LOCK_AT):
                if time.monotonic() >= deadline:
                    raise OSError(f"{self.path.name} is in use by another program")
                time.sleep(0.02)
            yield fd
        finally:
            os.close(fd)                # which also releases the lock

    def append(self, lines: list[bytes]) -> None:
        with self._open() as fd:
            end = os.lseek(fd, 0, os.SEEK_END)
            data = b"".join(line + b"\n" for line in lines)
            if end:
                os.lseek(fd, end - 1, os.SEEK_SET)
                if os.read(fd, 1) != b"\n":     # cut short by a power cut
                    data = b"\n" + data
            try:
                _write_at(fd, end, data)
                os.fsync(fd)
            except OSError:
                try:
                    os.ftruncate(fd, end)
                except OSError:
                    pass
                raise

    @contextmanager
    def taken(self) -> Iterator[Batch]:
        """Everything waiting. The file lets go of it when the block ends well, so the
        events have to be safe elsewhere by then. If this is cut off in between, they are
        found here again."""
        with self._open() as fd:
            data = _read_all(fd)
            batch = Batch(split(data))
            yield batch
            if not batch.keep:
                os.ftruncate(fd, 0)
            else:
                left = Counter(batch.keep)

                def new(raw: bytes) -> bytes | None:
                    left[raw] -= 1
                    return None if left[raw] >= 0 else b""
                _change(fd, data, new)
            os.fsync(fd)

    def change(self, new: Callable[[bytes], bytes | None]) -> int:
        """Ask ``new`` about every line: None keeps it, anything else takes its place, and
        ``b""`` removes it. Returns how many were changed."""
        if not self.size():
            return 0
        with self._open() as fd:
            done = _change(fd, _read_all(fd), new)
            if done:
                os.fsync(fd)
            return done


def _change(fd: int, data: bytes, new: Callable[[bytes], bytes | None]) -> int:
    """Lines are overwritten where they stand, so stopping half way loses no other line."""
    done, at, left = 0, 0, False
    for line in data.split(b"\n"):
        raw = line.strip(_BLANK)
        if raw:
            text = new(raw)
            left |= text != b""
            if text is not None:
                if len(text) > len(raw):
                    _write_at(fd, os.lseek(fd, 0, os.SEEK_END), b"\n" + text + b"\n")
                    text = b""
                _write_at(fd, at + line.index(raw), text.ljust(len(raw)))
                done += 1
        at += len(line) + 1
    if done and not left:
        os.ftruncate(fd, 0)
    return done


def _read_all(fd: int) -> bytes:
    os.lseek(fd, 0, os.SEEK_SET)
    parts = []
    while part := os.read(fd, 1 << 20):
        parts.append(part)
    return b"".join(parts)


def _write_at(fd: int, at: int, data: bytes) -> None:
    os.lseek(fd, at, os.SEEK_SET)
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]
