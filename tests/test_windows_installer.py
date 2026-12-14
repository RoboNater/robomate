"""Regression checks for the artifact-only Windows installer."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from timing import LIVENESS_S

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "installer" / "setup.sh"
WIZARD = ROOT / "installer" / "robomate-setup.nsi"
BUILD = ROOT / ".github" / "workflows" / "build-installer.yml"
SHA = "0123456789abcdef0123456789abcdef01234567"
BASH = shutil.which("bash")
POSIX_BASH = pytest.mark.skipif(
    os.name == "nt" or BASH is None, reason="POSIX stand-ins; native setup runs in Test Installer"
)


@pytest.fixture
def setup_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    shims = tmp_path / "shims"
    shims.mkdir()
    tool_bin = tmp_path / "tool bin"
    tool_bin.mkdir()
    (shims / "git").write_text(
        """#!/bin/sh
printf 'git:%s\\n' "$*" >> "$TRACE"
if [ "$1" = clone ]; then
    mkdir "$5"
fi
""",
        encoding="utf-8",
    )
    (shims / "uv").write_text(
        """#!/bin/sh
printf 'uv:%s\\n' "$*" >> "$TRACE"
case "$1" in
  --version) printf 'uv %s (test-standalone)\\n' "${UV_TEST_VERSION:-0.12.18}" ;;
  run)
    printf 'UV=%s\\n' "$UV" >> "$TRACE"
    exit "${INSTALL_RESULT:-0}"
    ;;
  tool)
    if [ "$2" = dir ] && [ "${3:-}" = --bin ]; then
        printf '%s\\n' "$TEST_TOOL_BIN"
    fi
    ;;
esac
""",
        encoding="utf-8",
    )
    (tool_bin / "robomate").write_text(
        '#!/bin/sh\nprintf \'tool:%s\\n\' "$*" >> "$TRACE"\n', encoding="utf-8"
    )
    for command in (shims / "git", shims / "uv", tool_bin / "robomate"):
        command.chmod(0o755)
    monkeypatch.delenv("BASH_ENV", raising=False)
    return {
        **os.environ,
        "PATH": os.pathsep.join((str(shims), os.defpath)),
        "USERPROFILE": str(tmp_path / "user with spaces"),
        "ROBOMATE_REF": SHA,
        "ROBOMATE_CHECKOUT": str(tmp_path / "source checkout"),
        "INSTALL_UV": "0",
        "INSTALL_PYTHON": "0",
        "HARNESSES": "",
        "LOG_FILE": str(tmp_path / "setup log"),
        "CORP_MODE": "0",
        "TEST_TOOL_BIN": str(tool_bin),
        "TRACE": str(tmp_path / "calls"),
        "UV": "not-the-detected-uv",
    }


def run_setup(environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    return subprocess.run(
        [BASH, str(SETUP)],
        env=environment,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=LIVENESS_S,
    )


@POSIX_BASH
def test_setup_uses_supported_installer_and_checkout_at_same_commit(
    setup_environment: dict[str, str], tmp_path: Path
) -> None:
    result = run_setup(setup_environment)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = Path(setup_environment["TRACE"]).read_text(encoding="utf-8").splitlines()
    assert (
        "uv:run --no-project --python 3.12 "
        f"https://raw.githubusercontent.com/RoboNater/robomate/{SHA}/scripts/install-tool.py "
        f"--ref {SHA}"
    ) in calls
    assert not any(call.startswith("uv:tool install ") for call in calls)
    assert f"UV={tmp_path / 'shims' / 'uv'}" in calls
    assert "uv:tool dir --bin" in calls
    assert "tool:install --list" in calls
    checkout = setup_environment["ROBOMATE_CHECKOUT"]
    assert Path(checkout).is_dir()
    assert f"git:-C {checkout} checkout --detach {SHA}" in calls


@POSIX_BASH
def test_failed_pinned_install_stops_setup(setup_environment: dict[str, str]) -> None:
    result = run_setup({**setup_environment, "INSTALL_RESULT": "17"})
    assert result.returncode != 0
    assert "The pinned robomate install failed" in result.stdout
    calls = Path(setup_environment["TRACE"]).read_text(encoding="utf-8")
    assert "uv:tool dir" not in calls
    assert "git:clone" not in calls


@POSIX_BASH
def test_setup_rejects_moving_ref(setup_environment: dict[str, str]) -> None:
    result = run_setup({**setup_environment, "ROBOMATE_REF": "main"})
    assert result.returncode != 0
    assert "ROBOMATE_REF must be a full" in result.stdout
    assert not Path(setup_environment["TRACE"]).exists()


@POSIX_BASH
def test_setup_rejects_old_uv_when_bootstrap_is_disabled(
    setup_environment: dict[str, str],
) -> None:
    result = run_setup({**setup_environment, "UV_TEST_VERSION": "0.12.17"})
    assert result.returncode != 0
    assert "Install standalone uv 0.12.18 or later" in result.stdout
    assert "uv:run" not in Path(setup_environment["TRACE"]).read_text(encoding="utf-8")


def test_build_resolves_dispatch_ref_before_compiling() -> None:
    workflow = BUILD.read_text(encoding="utf-8")
    checkout, resolve = workflow.split("      - name: Resolve release commit", 1)
    assert "ref: ${{ inputs.robomate_ref || github.sha }}" in checkout
    assert "path: release" in checkout
    resolve, build = resolve.split("      - name: Build installer", 1)
    assert "git -C release rev-parse --verify 'HEAD^{commit}'" in resolve
    assert '[[ "$sha" =~ ^[0-9a-f]{40}$ ]]' in resolve
    assert 'echo "sha=$sha" >> "$GITHUB_OUTPUT"' in resolve
    assert "ROBOMATE_SHA: ${{ steps.release.outputs.sha }}" in build
    assert '"-DROBOMATE_REF=$ROBOMATE_SHA"' in build
    assert "inputs.robomate_ref" not in resolve + build


def test_wizard_uses_the_allowlisted_zlib_decoder() -> None:
    script = WIZARD.read_text(encoding="utf-8")
    assert re.findall(r"(?im)^\s*SetCompressor\s+(.+)$", script) == ["/SOLID zlib"]


def test_build_is_manual_and_only_uploads_a_short_lived_test_artifact() -> None:
    workflow = BUILD.read_text(encoding="utf-8")
    events = workflow.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"(?m)^  ([\w-]+):", events) == ["workflow_dispatch"]
    assert re.findall(r"(?m)^  contents:\s*(\S+)$", workflow) == ["read"]
    assert set(re.findall(r"uses: ([^@\s]+)@", workflow)) == {
        "actions/checkout",
        "actions/upload-artifact",
    }
    assert not re.search(r"\bgh\s+release\b", workflow)
    artifact = workflow.split("      - name: Upload test artifact", 1)[1]
    assert "retention-days: 7" in artifact
