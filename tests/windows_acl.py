"""Native Windows NTFS DACL inspection helpers for ACL regression tests (#1064)."""

from __future__ import annotations

import ctypes
import re
import sys
from pathlib import Path

OWNER_ONLY_TRUSTEES = frozenset({"SY", "BA", "OW"})


def windows_dacl_sddl(path: Path) -> str:
    """Return the NTFS DACL SDDL string for *path* on native Windows."""
    if sys.platform != "win32":
        raise AssertionError("windows_dacl_sddl is Windows-only")
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    se_file_object = 1
    dacl_security_information = 0x00000004
    sddl_revision_1 = 1

    advapi32.GetNamedSecurityInfoW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = ctypes.c_uint
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_uint),
    ]
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    p_sd = ctypes.c_void_p()
    err = advapi32.GetNamedSecurityInfoW(
        str(path),
        se_file_object,
        dacl_security_information,
        None,
        None,
        None,
        None,
        ctypes.byref(p_sd),
    )
    assert err == 0, f"GetNamedSecurityInfoW failed for {path} with error {err}"
    p_str = ctypes.c_void_p()
    try:
        ok = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            p_sd,
            sddl_revision_1,
            dacl_security_information,
            ctypes.byref(p_str),
            None,
        )
        assert ok != 0, (
            f"ConvertSecurityDescriptorToStringSecurityDescriptorW failed for {path}: "
            f"{ctypes.get_last_error()}"
        )
        assert p_str.value is not None
        try:
            return ctypes.wstring_at(p_str.value)
        finally:
            kernel32.LocalFree(p_str)
    finally:
        kernel32.LocalFree(p_sd)


def sddl_trustees(sddl: str) -> set[str]:
    """Extract trustee SIDs / abbreviations from an SDDL DACL string."""
    aces = re.findall(r"\(([^()]+)\)", sddl)
    assert aces, f"Expected at least one ACE in SDDL: {sddl}"
    return {ace.split(";")[5] for ace in aces}


def assert_windows_dacl_inherits(path: Path) -> None:
    """Assert *path* keeps inherited NTFS ACLs rather than an OWNER RIGHTS-only DACL."""
    sddl = windows_dacl_sddl(path)
    assert not sddl.startswith("D:P"), f"Expected non-protected DACL on {path}: {sddl}"
    trustees = sddl_trustees(sddl)
    assert not (trustees <= OWNER_ONLY_TRUSTEES), (
        f"Expected inherited user/group ACEs on {path}, got OWNER RIGHTS-only: {sddl}"
    )


def assert_windows_dacl_owner_only(path: Path) -> None:
    """Assert *path* has a protected OWNER RIGHTS-only DACL (mode 0o700 boundary)."""
    sddl = windows_dacl_sddl(path)
    assert sddl.startswith("D:P"), f"Expected protected DACL on {path}: {sddl}"
    trustees = sddl_trustees(sddl)
    assert trustees <= OWNER_ONLY_TRUSTEES, (
        f"Unexpected trustees on private boundary {path}: {sddl}"
    )
