"""One queue-sync tick at a time per database, across processes.

A tick reads every rep's dialer queue, plans against what it read and then adds numbers.
Two ticks that overlap — the n8n schedule firing while a slow tick still waits out a rate
limit, or the cron CLI and the API route running together — both read a queue without the
number and both add it: the rep's dialer holds the lead twice and it can be rung twice
before the next tick trims the duplicate. `TickLock` makes the second tick give up at
once (`TickBusy`) instead of waiting, so the caller can report "skipped" and the next
scheduled tick replans from the live queues.

The lock is an advisory `flock` on `<db>.sync-lock`, released by the kernel when the
holding process dies, so a crashed tick never leaves a stale lock behind. POSIX only.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from types import TracebackType


class TickBusy(RuntimeError):
    """Another tick holds the lock for this database; nothing was read or called."""


def lock_path(db_path: str) -> Path:
    if db_path == ":memory:":
        raise ValueError("a tick lock needs a database file, not :memory:")
    return Path(f"{db_path}.sync-lock")


class TickLock:
    def __init__(self, db_path: str) -> None:
        self.path = lock_path(db_path)
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            raise TickBusy("this TickLock is already held")
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise TickBusy(f"another queue-sync tick is running ({self.path.name})") from None
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> TickLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
