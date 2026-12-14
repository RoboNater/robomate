"""Agent-writable directory permissions differ from hub-private directories."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent_hub_common import agent_dirs


@pytest.mark.parametrize(("platform", "mode"), [("nt", 0o777), ("posix", 0o700)])
def test_agent_directory_mode(monkeypatch: pytest.MonkeyPatch, platform: str, mode: int) -> None:
    monkeypatch.setattr(agent_dirs, "os", SimpleNamespace(name=platform))
    assert agent_dirs.agent_dir_mode() == mode


@pytest.mark.skipif(os.name != "nt", reason="Windows security descriptors")
def test_windows_agent_directory_dacl_is_not_protected(tmp_path: Path) -> None:
    import ctypes
    from ctypes import wintypes

    path = tmp_path / "agent"
    path.mkdir(mode=agent_dirs.agent_dir_mode())
    windll = ctypes.__dict__["WinDLL"]
    security = windll("advapi32", use_last_error=True)
    kernel = windll("kernel32", use_last_error=True)
    descriptor = ctypes.c_void_p()
    get_info = security.GetNamedSecurityInfoW
    get_info.argtypes = [
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    get_info.restype = wintypes.DWORD
    assert get_info(str(path), 1, 4, None, None, None, None, ctypes.byref(descriptor)) == 0
    try:
        control = wintypes.WORD()
        revision = wintypes.DWORD()
        security.GetSecurityDescriptorControl.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.WORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        assert security.GetSecurityDescriptorControl(
            descriptor, ctypes.byref(control), ctypes.byref(revision)
        )
        assert not control.value & 0x1000  # SE_DACL_PROTECTED
    finally:
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree(descriptor)
