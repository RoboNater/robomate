"""Cross-process whole-line appends for a run's agent log (#791).

``start-run.py`` opens ``logs/<agent>.log`` in append mode and a hand
``agent-launcher.py resume`` appends to the same file. On POSIX an ``O_APPEND``
write is one contiguous append, but on Windows the CRT implements append as a
seek followed by a write, and a buffered text stream can split a long line into
several writes. Every cooperating writer therefore takes the same advisory
lock on a sibling ``<log>.lock`` file for one complete line: a byte-range lock
on Windows, ``flock`` on POSIX. A line longer than a buffer still lands whole.

``RunLog`` (a hand resume) writes encoded lines through :class:`LockedLog`.
A launcher started by ``start-run.py`` finds the log path in
``ROBOMATE_RUN_LOG_FILE`` and wraps its standard streams with
:class:`LockedLines`, which appends each complete line through that same
:class:`LockedLog` under the lock. It never relies on the append position of
the redirected handle ``start-run.py`` passed to the child: on Windows that
inherited handle does not carry the CRT's append flag.
"""

from __future__ import annotations

import errno
import os
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

#: ``start-run.py`` tells its launcher which run log its stdout/stderr already is.
RUN_LOG_ENV = "ROBOMATE_RUN_LOG_FILE"
#: The sibling lock file every writer of one log holds around a whole line.
LOCK_SUFFIX = ".lock"
LOCK_POLL_S = 0.01

if os.name == "nt":
    import msvcrt

    def _lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EDEADLK):
                    raise
                time.sleep(LOCK_POLL_S)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class LockedLog:
    """An append handle whose whole-line writes are serialized across processes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock_path = path.with_name(path.name + LOCK_SUFFIX)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
        self._fd = os.open(path, flags, 0o666)
        try:
            self._lock_fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o666)
        except OSError:
            os.close(self._fd)
            raise
        self._thread_lock = threading.RLock()
        self._depth = 0

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Hold the log's cross-process lock; re-entry on one thread holds it once."""

        with self._thread_lock:
            if self._depth == 0:
                _lock(self._lock_fd)
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0:
                    _unlock(self._lock_fd)

    def append_line(self, line: str) -> None:
        """Append one whole UTF-8 line; a missing trailing newline is completed."""

        if not line.endswith("\n"):
            line += "\n"
        data = line.encode("utf-8", "replace")
        with self.locked():
            # O_APPEND already appends, but an explicit end seek keeps the append
            # honest on Windows handles that did not carry the CRT append flag.
            os.lseek(self._fd, 0, os.SEEK_END)
            while data:
                written = os.write(self._fd, data)
                if written <= 0:
                    raise OSError(errno.EIO, f"append to {self.path} wrote no bytes")
                data = data[written:]

    def close(self) -> None:
        try:
            os.close(self._fd)
        finally:
            os.close(self._lock_fd)


class LockedLines:
    """A text stream that writes complete lines through ``lock`` to its target."""

    def __init__(self, stream: TextIO, log: LockedLog) -> None:
        self._stream = stream
        self._log = log
        self._pending = ""
        self._lock = threading.RLock()

    def write(self, text: str) -> int:
        with self._lock:
            self._pending += text
            while "\n" in self._pending:
                line, self._pending = self._pending.split("\n", 1)
                self._write(line + "\n")
        return len(text)

    def _write(self, line: str) -> None:
        try:
            # Write through this process's own append handle. The redirected
            # stdout handle a launcher inherits from start-run.py did not keep
            # the CRT append flag on Windows, so writing through the stream
            # itself could restart at offset 0 there.
            self._log.append_line(line)
        except OSError:
            if os.name == "nt":
                # The inherited handle has no known append position; dropping
                # this line is safer than overwriting earlier log lines.
                return
            # POSIX keeps O_APPEND in the shared file description, so the
            # inherited stream is still a whole-line append target.
            self._stream.write(line)
            self._stream.flush()

    def flush(self) -> None:
        with self._lock:
            if self._pending:
                self._write(self._pending)
                self._pending = ""
            with self._log.locked():
                self._stream.flush()

    def __getattr__(self, name: str) -> object:
        return getattr(self._stream, name)


def install_stdout_locking() -> LockedLog | None:
    """Wrap this process's stdout and stderr when ``start-run.py`` named the log."""

    raw = os.environ.get(RUN_LOG_ENV)
    if not raw:
        return None
    try:
        log = LockedLog(Path(raw))
    except (OSError, ValueError) as exc:
        print(
            f"warning: cannot lock {raw} for whole-line appends ({exc}); output continues unlocked",
            file=sys.stderr,
            flush=True,
        )
        return None
    sys.stdout = LockedLines(sys.stdout, log)
    sys.stderr = LockedLines(sys.stderr, log)
    return log
