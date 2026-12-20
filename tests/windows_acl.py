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


def sddl_aces(sddl: str) -> list[list[str]]:
    """Parse ACE tuples from an SDDL DACL string."""
    aces = re.findall(r"\(([^()]+)\)", sddl)
    assert aces, f"Expected at least one ACE in SDDL: {sddl}"
    return [ace.split(";") for ace in aces]


def sddl_trustees(sddl: str) -> set[str]:
    """Extract trustee SIDs / abbreviations from an SDDL DACL string."""
    return {parts[5] for parts in sddl_aces(sddl)}


def assert_windows_dacl_inherits(path: Path) -> None:
    """Assert *path* keeps inherited NTFS ACLs rather than setting a protected 0o700 DACL.

    Under pytest's `tmp_path`, `getbasetemp()` itself calls `mkdir(mode=0o700)`,
    so inherited ACEs on CI runners can still list SY/BA/OW, but every ACE is
    marked `ID` (INHERITED_ACE) and the DACL is not `D:P` (SE_DACL_PROTECTED).
    """
    sddl = windows_dacl_sddl(path)
    assert not sddl.startswith("D:P"), f"Expected non-protected DACL on {path}: {sddl}"
    aces = sddl_aces(sddl)
    assert all("ID" in parts[1] for parts in aces), (
        f"Expected only inherited (ID) ACEs on {path}, got explicit ACEs: {sddl}"
    )


def assert_windows_dacl_owner_only(path: Path) -> None:
    """Assert *path* enforces a mode-0o700 OWNER RIGHTS-only DACL boundary.

    Directories created with `mode=0o700` on Python 3.12.4+ Windows have a
    protected DACL (`D:P`) with only SY/BA/OW trustees; files inside them
    inherit that trustee set from the protected parent directory.
    """
    sddl = windows_dacl_sddl(path)
    if path.is_dir():
        assert sddl.startswith("D:P"), f"Expected protected DACL on {path}: {sddl}"
    else:
        parent_sddl = windows_dacl_sddl(path.parent)
        assert parent_sddl.startswith("D:P"), (
            f"Expected protected DACL on parent of {path}: {parent_sddl}"
        )
    trustees = sddl_trustees(sddl)
    assert trustees <= OWNER_ONLY_TRUSTEES, (
        f"Unexpected trustees on private boundary {path}: {sddl}"
    )
