"""A private controlling terminal for an interactive POSIX harness."""

from __future__ import annotations

import errno
import os
import pty
import select
import signal
import subprocess
import sys
import termios
import time
import tty
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import BinaryIO

import launcher_common as common

# Popen creates the session before this bootstrap runs. Attaching its terminal
# in the exec'd Python process avoids running Python in a Popen preexec_fn.
_ATTACH_TERMINAL = """\
import errno, fcntl, os, sys, termios
notify = int(sys.argv[1])
try:
    os.set_inheritable(notify, False)
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    os.execvp(sys.argv[2], sys.argv[2:])
except OSError as exc:
    os.write(notify, str(exc.errno or errno.EIO).encode("ascii"))
    os._exit(1)
"""
_RELAY_POLL_S = 0.1
_CHUNK_SIZE = 4096


class InteractiveTerminal:
    def __init__(self) -> None:
        self.interrupted = False
        self.master: int | None = None
        self.slave: BinaryIO | None = None
        self.child: subprocess.Popen[str] | None = None
        self.output_fd = 1
        self.descendants: dict[int, str] = {}

    def interrupt(self, *_: object) -> None:
        self.interrupted = True

    def start(self, argv: list[str], *, cwd: Path, env: Mapping[str, str]) -> subprocess.Popen[str]:
        if self.slave is None:
            self.child, _ = common.start_harness(argv, cwd=cwd, env=env)
            return self.child

        with self.slave, ExitStack() as fds:
            slave = self.slave.fileno()
            ready, notify = os.pipe()
            fds.callback(os.close, ready)
            try:
                self.child, _ = common.start_harness(
                    [sys.executable, "-ISc", _ATTACH_TERMINAL, str(notify), *argv],
                    cwd=cwd,
                    env=env,
                    stdin=slave,
                    stdout=slave if os.isatty(1) else None,
                    stderr=slave if os.isatty(2) else None,
                    pass_fds=(notify,),
                )
            finally:
                os.close(notify)
            # EOF after exec, or an errno if setup or exec failed. The
            # launch row must only describe a harness that actually started.
            failure = os.read(ready, 32)
            if failure:
                error = int(failure)
                self.child.wait()
                self.child = None
                raise OSError(error, os.strerror(error), argv[0])
            return self.child

    def wait(self, child: subprocess.Popen[str]) -> int:
        master = self.master
        input_open = master is not None
        pending = b""
        deadline = None
        try:
            while not child_has_exited(child):
                if self.interrupted and deadline is None:
                    self.descendants = common.collect_descendants(child.pid)
                    common.signal_harness_group(child.pid, signal.SIGTERM)
                    common.signal_verified_descendants(self.descendants, signal.SIGTERM)
                    deadline = time.monotonic() + common.CHILD_KILL_AFTER_S
                    input_open = False
                    pending = b""
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if master is None:
                    select.select([], [], [], _RELAY_POLL_S)
                    continue
                size = termios.tcgetwinsize(0)
                if size != termios.tcgetwinsize(master):
                    termios.tcsetwinsize(master, size)
                readers = [master, 0] if input_open and not pending else [master]
                readable, writable, _ = select.select(
                    readers, [master] if pending else [], [], _RELAY_POLL_S
                )
                if master in readable and not relay_output(master, self.output_fd):
                    # The child can close its terminal before it exits.
                    master = None
                if 0 in readable:
                    pending = os.read(0, _CHUNK_SIZE)
                    input_open = bool(pending)
                if master is not None and master in writable:
                    with suppress(BlockingIOError):
                        pending = pending[os.write(master, pending) :]
        finally:
            code = self.finish(child)
        if master is not None:
            # Keep output already buffered at exit, even with the group gone.
            deadline = time.monotonic() + common.RELAY_GRACE_S
            while (
                time.monotonic() < deadline
                and select.select([master], [], [], 0)[0]
                and relay_output(master, self.output_fd)
            ):
                pass
        return code

    def finish(self, child: subprocess.Popen[str]) -> int:
        if self.interrupted and child.returncode is None:
            common.expand_descendants(self.descendants, root_pid=child.pid)
        if child.returncode is None:
            # The child is either running or unreaped, so its PID still
            # identifies our group even if it exits before the signal.
            common.signal_harness_group(child.pid, signal.SIGKILL)
        else:
            common.finish_harness_group(child.pid)
        code = child.wait()
        self.child = None
        common.terminate_descendants(self.descendants)
        return code


def child_has_exited(child: subprocess.Popen[str]) -> bool:
    if hasattr(os, "waitid"):
        # Leave the child's PID reserved until the group has been cleaned up.
        return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    return child.poll() is not None


def relay_output(master: int, output_fd: int) -> bool:
    try:
        data = os.read(master, _CHUNK_SIZE)
    except BlockingIOError:
        return True
    except OSError as exc:
        # Linux returns EIO when the last slave descriptor is closed.
        if exc.errno != errno.EIO:
            raise
        return False
    remaining = memoryview(data)
    while remaining:
        remaining = remaining[os.write(output_fd, remaining) :]
    return bool(data)


@contextmanager
def interactive_terminal() -> Iterator[InteractiveTerminal]:
    terminal = InteractiveTerminal()
    with ExitStack() as restore:
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            previous = signal.signal(sig, terminal.interrupt)
            restore.callback(signal.signal, sig, previous)
        if os.isatty(0):
            terminal.master, slave = pty.openpty()
            restore.callback(os.close, terminal.master)
            os.set_blocking(terminal.master, False)
            terminal.slave = restore.enter_context(os.fdopen(slave, "rb", buffering=0))
            if not os.isatty(1):
                terminal.output_fd = os.open(os.ttyname(0), os.O_WRONLY | os.O_NOCTTY)
                restore.callback(os.close, terminal.output_fd)
            attributes = termios.tcgetattr(0)
            termios.tcsetattr(slave, termios.TCSANOW, attributes)
            termios.tcsetwinsize(slave, termios.tcgetwinsize(0))
            # The real terminal stays in the launcher's foreground group.
            # Its raw bytes go to the harness's own terminal line discipline.
            restore.callback(termios.tcsetattr, 0, termios.TCSADRAIN, attributes)
            tty.setraw(0, termios.TCSANOW)
        try:
            yield terminal
        finally:
            if terminal.child is not None:
                terminal.finish(terminal.child)
