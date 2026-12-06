"""Windows job ownership for harness processes started by the agent launcher."""

from __future__ import annotations

import ctypes
import re
import signal
import subprocess
import uuid
from contextlib import suppress
from ctypes import wintypes
from typing import Any

import pywintypes
import win32api
import win32con
import win32job

_JOB_PREFIX = "Local\\robomate-harness-"
_JOB_NAME = re.compile(re.escape(_JOB_PREFIX) + r"[0-9a-f]{32}")
_CREATE_SUSPENDED = 0x00000004
_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002
_JOB_OBJECT_TERMINATE = 0x0008
_ERROR_FILE_NOT_FOUND = 2
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_DWORD_ERROR = 0xFFFFFFFF


class _ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("usage", wintypes.DWORD),
        ("thread_id", wintypes.DWORD),
        ("owner_pid", wintypes.DWORD),
        ("base_priority", wintypes.LONG),
        ("delta_priority", wintypes.LONG),
        ("flags", wintypes.DWORD),
    ]


def _resume_primary_thread(pid: int) -> None:
    # Popen closes the primary thread handle. The still-suspended process has
    # only its initial thread, which we can reopen through the Tool Help API.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    entry_args = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)]
    kernel.Thread32First.argtypes = entry_args
    kernel.Thread32Next.argtypes = entry_args
    kernel.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenThread.restype = wintypes.HANDLE
    kernel.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel.ResumeThread.restype = wintypes.DWORD
    snapshot = kernel.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
    if snapshot == _INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = _ThreadEntry()
        entry.size = ctypes.sizeof(entry)
        found = kernel.Thread32First(snapshot, ctypes.byref(entry))
        while found:
            if entry.owner_pid == pid:
                thread = kernel.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.thread_id)
                if not thread:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    if kernel.ResumeThread(thread) == _DWORD_ERROR:
                        raise ctypes.WinError(ctypes.get_last_error())
                finally:
                    win32api.CloseHandle(thread)
                return
            entry.size = ctypes.sizeof(entry)
            found = kernel.Thread32Next(snapshot, ctypes.byref(entry))
        raise OSError(f"could not find the primary thread of suspended harness pid {pid}")
    finally:
        win32api.CloseHandle(snapshot)


class HarnessJob:
    """A non-inherited, kill-on-close job, with a unique name for orphan stop."""

    def __init__(self) -> None:
        self.name = _JOB_PREFIX + uuid.uuid4().hex
        self.handle = win32job.CreateJobObject(None, self.name)
        try:
            # Omit both breakaway flags. An enclosing job may reject nesting,
            # in which case start() fails before running any harness code.
            win32job.SetInformationJobObject(
                self.handle,
                win32job.JobObjectExtendedLimitInformation,
                {
                    "BasicLimitInformation": {
                        "LimitFlags": win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                    }
                },
            )
        except BaseException:
            self.close()
            raise

    def start(self, argv: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        child = subprocess.Popen(argv, creationflags=_CREATE_SUSPENDED, **kwargs)
        try:
            access = win32api.OpenProcess(
                win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, child.pid
            )
            try:
                win32job.AssignProcessToJobObject(self.handle, access)
            finally:
                win32api.CloseHandle(access)
            _resume_primary_thread(child.pid)
        except BaseException:
            with suppress(OSError):
                child.kill()
            child.wait()
            raise
        return child

    def terminate(self) -> None:
        try:
            win32job.TerminateJobObject(self.handle, signal.SIGTERM)
        except pywintypes.error:
            # Closing our kill-on-close handle also stops the job. This
            # path can run if the root exits between poll and termination.
            self.close()

    def close(self) -> None:
        win32api.CloseHandle(self.handle)


def start_in_job(argv: list[str], **kwargs: Any) -> tuple[subprocess.Popen[str], HarnessJob]:
    job = None
    try:
        job = HarnessJob()
        return job.start(argv, **kwargs), job
    except BaseException as exc:
        if job is not None:
            job.close()
        if isinstance(exc, pywintypes.error):
            raise OSError(f"could not set up the harness job: {exc}") from exc
        raise


def stop_named_job(name: str) -> bool:
    """Terminate a recorded job, returning False when it has already closed."""

    if _JOB_NAME.fullmatch(name) is None:
        raise OSError("invalid recorded robomate harness job name")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenJobObjectW.restype = wintypes.HANDLE
    handle = kernel.OpenJobObjectW(_JOB_OBJECT_TERMINATE, False, name)
    if not handle:
        error = ctypes.get_last_error()
        if error == _ERROR_FILE_NOT_FOUND:
            return False
        raise ctypes.WinError(error)
    try:
        win32job.TerminateJobObject(handle, signal.SIGTERM)
    except pywintypes.error as exc:
        raise OSError(f"could not terminate the recorded harness job: {exc}") from exc
    finally:
        win32api.CloseHandle(handle)
    return True
