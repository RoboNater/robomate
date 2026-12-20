"""Private per-consultation storage and recovery for OpenCode login copies."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from agent_hub_common.registry import process_alive
from agent_hub_common.sharing import SHARING_RETRY_DELAYS_S, retry_sharing_violation

PREFIX = "robomate-doctor-"
MARKER_SUFFIX = ".cleanup.json"
NAME = re.compile(r"robomate-doctor-[A-Za-z0-9_-]+")


def _windows_security(path: Path, action: str) -> bool:
    # Windows PowerShell's .NET Framework overload applies the DACL during
    # creation, including on Python 3.12 where mkdir ignores mode on Windows.
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$path = $env:ROBOMATE_DOCTOR_PRIVATE_PATH
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
if ($env:ROBOMATE_DOCTOR_PRIVATE_ACTION -eq 'create') {
    $security = [System.Security.AccessControl.DirectorySecurity]::new()
    $security.SetOwner($user)
    $security.SetAccessRuleProtection($true, $false)
    $rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
        $user, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
    $security.AddAccessRule($rule)
    [System.IO.Directory]::CreateDirectory($path, $security) | Out-Null
}
if ($env:ROBOMATE_DOCTOR_PRIVATE_ACTION -eq 'marker') {
    $security = [System.IO.File]::GetAccessControl($path)
    $security.SetOwner($user)
    [System.IO.File]::SetAccessControl($path, $security)
}
if ([System.IO.Directory]::Exists($path)) {
    $acl = [System.IO.Directory]::GetAccessControl($path)
} else {
    $acl = [System.IO.File]::GetAccessControl($path)
}
if ($acl.GetOwner([System.Security.Principal.SecurityIdentifier]) -ne $user) { exit 2 }
if ($env:ROBOMATE_DOCTOR_PRIVATE_ACTION -eq 'create') {
    $rules = $acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier])
    if (!$acl.AreAccessRulesProtected -or $rules.Count -ne 1 -or
        $rules[0].IdentityReference -ne $user) { exit 2 }
}
"""
    executable = (
        Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
        / "System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    # PowerShell 7's module path can contain modules incompatible with 5.1.
    environment = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
    environment.update(
        ROBOMATE_DOCTOR_PRIVATE_PATH=str(path), ROBOMATE_DOCTOR_PRIVATE_ACTION=action
    )
    try:
        result = subprocess.run(
            [str(executable), "-NoProfile", "-NonInteractive", "-Command", script],
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise OSError("Windows PowerShell timed out checking the directory ACL") from None
    if result.returncode in (0, 2):
        return result.returncode == 0
    detail = " ".join(result.stderr.split())[:400]
    raise OSError(
        f"Windows PowerShell ACL check exited {result.returncode}: {detail or 'no detail'}"
    )


def _plain_path(info: os.stat_result, *, directory: bool) -> bool:
    matches = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    return matches and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _owned(path: Path, info: os.stat_result) -> bool:
    if sys.platform == "win32":
        return _windows_security(path, "owner")
    return info.st_uid == os.getuid()


def cleanup_roots() -> list[Path]:
    """Return validated roots in preferred allocation order."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") if sys.platform.startswith("linux") else None
    roots: list[Path] = []
    for candidate, private in [(runtime, True), (tempfile.gettempdir(), False)]:
        if not candidate or not (path := Path(candidate)).is_absolute():
            continue
        try:
            info = path.lstat()
            if not _plain_path(info, directory=True):
                continue
            if sys.platform != "win32" and info.st_mode & 0o022:
                if not (info.st_mode & stat.S_ISVTX and info.st_uid in (0, os.getuid())):
                    continue
            if private and (not _owned(path, info) or stat.S_IMODE(info.st_mode) != 0o700):
                continue
            root = path.resolve(strict=True)
            if root not in roots:
                roots.append(root)
        except OSError:
            continue
    return roots


def private_data_path(run_dir: Path, consultation_id: str) -> Path:
    for root in cleanup_roots():
        if not root.is_relative_to(run_dir.resolve()):
            return root / (PREFIX + consultation_id)
    raise OSError("no safe runtime or temporary directory outside the run")


def marker_path(data: Path) -> Path:
    return data.with_name(data.name + MARKER_SUFFIX)


def create_pending(data: Path, provider: str | None) -> None:
    if sys.platform == "win32":
        # A random suffix in the caller avoids collisions between simultaneous runs.
        if data.exists() or not _windows_security(data, "create"):
            raise OSError("could not create an owner-only OpenCode data directory")
    else:
        data.mkdir(mode=0o700)
    try:
        write_pending(data, provider, [], initial=True)
    except BaseException:
        retry_sharing_violation(lambda: shutil.rmtree(data), SHARING_RETRY_DELAYS_S)
        raise


def write_pending(
    data: Path, provider: str | None, credential_ids: list[str], *, initial: bool = False
) -> None:
    marker = marker_path(data)
    temporary: Path | None = None
    try:
        # Publish complete metadata atomically. Moving within the volume
        # preserves the owner-only ACL inherited from the private directory.
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=data, delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(
                {
                    "pid": os.getpid(),
                    "ephemeral_dir": str(data),
                    "integration_id": provider,
                    "credential_ids": credential_ids,
                    "created_at": datetime.now(UTC).isoformat(),
                },
                stream,
            )
            stream.flush()
            os.fsync(stream.fileno())
        # An elevated Windows token can create files owned by Administrators.
        # A link or same-volume rename preserves that owner, so set it first.
        if sys.platform == "win32" and not _windows_security(temporary, "marker"):
            raise OSError("could not set the OpenCode cleanup marker owner to the current user")
        if initial:
            os.link(temporary, marker)
        else:
            retry_sharing_violation(lambda: os.replace(temporary, marker), SHARING_RETRY_DELAYS_S)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def remove_pending(data: Path) -> None:
    """Keep the marker available for retry if the directory cannot be removed."""
    try:
        retry_sharing_violation(lambda: shutil.rmtree(data), SHARING_RETRY_DELAYS_S)
    except FileNotFoundError:
        if data.exists() or data.is_symlink():
            raise
    marker_path(data).unlink(missing_ok=True)


def sweep_pending() -> None:
    for root in cleanup_roots():
        for marker in root.glob(f"{PREFIX}*{MARKER_SUFFIX}"):
            try:
                _sweep_marker(root, marker)
            except (OSError, ValueError, RecursionError) as exc:
                print(
                    f"Warning: could not clear doctor cleanup marker {marker}: {exc}",
                    file=sys.stderr,
                )


def _sweep_marker(root: Path, marker: Path) -> None:
    info = marker.lstat()
    if not _plain_path(info, directory=False):
        raise ValueError("marker is not a regular file")
    if not _owned(marker, info):
        raise ValueError("marker is owned by another user")
    if info.st_size > 65536:
        raise ValueError("marker exceeds the metadata size limit")
    payload = json.loads(marker.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("marker metadata is not an object")
    pid = payload.get("pid")
    if type(pid) is not int or not 0 < pid <= 2**31 - 1:
        raise ValueError("marker has no valid process ID")
    if process_alive(pid):
        return
    name = marker.name.removesuffix(MARKER_SUFFIX)
    target = root / name
    recorded_path = payload.get("ephemeral_dir")
    # Windows can render the same absolute path with different case or separators.
    # Only the directory derived from the marker's name is ever removed.
    if (
        not NAME.fullmatch(name)
        or not isinstance(recorded_path, str)
        or Path(recorded_path) != target
    ):
        raise ValueError("marker target does not match its expected direct child")
    try:
        info = target.lstat()
    except FileNotFoundError:
        marker.unlink(missing_ok=True)
        return
    if not _plain_path(info, directory=True):
        raise ValueError("marker target is not a regular directory")
    if not _owned(target, info):
        raise ValueError("marker target is owned by another user")
    remove_pending(target)
