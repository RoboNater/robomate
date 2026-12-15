"""Regression checks for the Windows installer wizard and its build and publish workflows."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
from timing import LIVENESS_S

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "installer" / "setup.sh"
WIZARD = ROOT / "installer" / "robomate-setup.nsi"
BUILD = ROOT / ".github" / "workflows" / "build-installer.yml"
PUBLISH = ROOT / ".github" / "workflows" / "publish-installer.yml"
NATIVE_TEST = ROOT / ".github" / "workflows" / "test-installer.yml"
SHA = "0123456789abcdef0123456789abcdef01234567"
BASH = shutil.which("bash")
GIT = shutil.which("git")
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
printf 'git-home:%s\\n' "$HOME" >> "$TRACE"
if [ -n "${GIT_CONFIG_TEST:-}" ]; then
    "$GIT_CONFIG_TEST" config --global --get http.sslBackend >> "$TRACE"
fi
if [ "$1" = --version ] && [ -n "${GIT_VERSION_FAILURE:-}" ]; then
    exit 1
fi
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
  python) printf '%s\\n' "$TEST_PYTHON" ;;
  run)
    printf 'UV=%s\\n' "$UV" >> "$TRACE"
    printf 'UV_PYTHON=%s\\n' "$UV_PYTHON" >> "$TRACE"
    printf 'UV_SYSTEM_CERTS=%s\\n' "${UV_SYSTEM_CERTS:-}" >> "$TRACE"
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
        """#!/bin/sh
printf 'tool:%s\\n' "$*" >> "$TRACE"
if [ "$1" = install ] && [ "$2" = "${HARNESS_FAILURE:-}" ]; then
    exit 1
fi
""",
        encoding="utf-8",
    )
    for command in (shims / "git", shims / "uv", tool_bin / "robomate"):
        command.chmod(0o755)
    monkeypatch.delenv("BASH_ENV", raising=False)
    return {
        **os.environ,
        "PATH": os.pathsep.join((str(shims), os.defpath)),
        "HOME": str(tmp_path / "msys home"),
        "USERPROFILE": str(tmp_path / "user with spaces"),
        "ROBOMATE_REF": SHA,
        "ROBOMATE_CHECKOUT": str(tmp_path / "source checkout"),
        "INSTALL_UV": "0",
        "INSTALL_PYTHON": "0",
        "HARNESSES": "",
        "LOG_FILE": str(tmp_path / "setup log"),
        "CORP_MODE": "0",
        "TEST_TOOL_BIN": str(tool_bin),
        "TEST_PYTHON": str(tmp_path / "selected python" / "python"),
        "TRACE": str(tmp_path / "calls"),
        "UV": "not-the-detected-uv",
        "UV_PYTHON": "",
        "UV_SYSTEM_CERTS": "",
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
        f"uv:run --no-project --python {setup_environment['TEST_PYTHON']} "
        f"https://raw.githubusercontent.com/RoboNater/robomate/{SHA}/scripts/install-tool.py "
        f"--ref {SHA}"
    ) in calls
    assert not any(call.startswith("uv:tool install ") for call in calls)
    assert f"UV={tmp_path / 'shims' / 'uv'}" in calls
    assert f"UV_PYTHON={setup_environment['TEST_PYTHON']}" in calls
    assert "uv:tool dir --bin" in calls
    assert "tool:--help" in calls
    checkout = setup_environment["ROBOMATE_CHECKOUT"]
    assert Path(checkout).is_dir()
    assert f"git:-C {checkout} checkout --detach {SHA}" in calls


@POSIX_BASH
@pytest.mark.skipif(GIT is None, reason="Git is required for the profile configuration check")
def test_git_reads_windows_profile_with_a_different_msys_home(
    setup_environment: dict[str, str],
) -> None:
    assert GIT is not None
    profile = Path(setup_environment["USERPROFILE"])
    profile.mkdir()
    (profile / ".gitconfig").write_text("[http]\n    sslBackend = schannel\n", encoding="utf-8")
    environment = {**setup_environment, "GIT_CONFIG_TEST": GIT}
    environment.pop("GIT_CONFIG_GLOBAL", None)
    result = run_setup(environment)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = Path(setup_environment["TRACE"]).read_text(encoding="utf-8").splitlines()
    assert {line for line in calls if line.startswith("git-home:")} == {f"git-home:{profile}"}
    assert "schannel" in calls


@POSIX_BASH
def test_setup_rejects_relative_checkout_before_install(setup_environment: dict[str, str]) -> None:
    result = run_setup({**setup_environment, "ROBOMATE_CHECKOUT": "checkout"})
    assert result.returncode != 0
    assert "Choose an absolute path" in result.stdout
    assert not Path(setup_environment["TRACE"]).exists()


@POSIX_BASH
def test_setup_stops_when_git_is_unavailable(setup_environment: dict[str, str]) -> None:
    result = run_setup({**setup_environment, "GIT_VERSION_FAILURE": "1"})
    assert result.returncode != 0
    assert "Git is required" in result.stdout
    assert "uv:run" not in Path(setup_environment["TRACE"]).read_text(encoding="utf-8")


@POSIX_BASH
def test_corporate_setup_passes_system_trust_to_uv(setup_environment: dict[str, str]) -> None:
    result = run_setup({**setup_environment, "CORP_MODE": "1"})
    assert result.returncode == 0, result.stdout + result.stderr
    calls = Path(setup_environment["TRACE"]).read_text(encoding="utf-8").splitlines()
    assert "UV_SYSTEM_CERTS=true" in calls


@POSIX_BASH
@pytest.mark.parametrize("download_fails", ["yes", "no"])
def test_uv_bootstrap_diagnoses_a_download_or_installer_failure(
    setup_environment: dict[str, str], tmp_path: Path, download_fails: str
) -> None:
    curl = tmp_path / "shims" / "curl"
    curl.write_text(
        """#!/bin/sh
if [ "$DOWNLOAD_FAILS" = yes ]; then exit 1; fi
for argument do destination=$argument; done
printf 'exit 1\\n' > "$destination"
""",
        encoding="utf-8",
    )
    curl.chmod(0o755)
    result = run_setup(
        {
            **setup_environment,
            "CORP_MODE": "1",
            "INSTALL_UV": "1",
            "UV_TEST_VERSION": "0.12.17",
            "DOWNLOAD_FAILS": download_fails,
        }
    )
    assert result.returncode != 0
    assert "Could not bootstrap uv" in result.stdout
    assert "install standalone uv first" in result.stdout


@POSIX_BASH
def test_harness_mapping_and_failure_are_reported(
    setup_environment: dict[str, str], tmp_path: Path
) -> None:
    for name in ("claude", "codex.cmd", "opencode", "agy"):
        (tmp_path / "shims" / name).touch()
        (tmp_path / "shims" / name).chmod(0o755)
    result = run_setup(
        {
            **setup_environment,
            "HARNESSES": "claude-code codex opencode antigravity",
            "HARNESS_FAILURE": "opencode",
        }
    )
    calls = Path(setup_environment["TRACE"]).read_text(encoding="utf-8").splitlines()
    assert [call for call in calls if call.startswith("tool:install ")] == [
        "tool:install claude-code",
        "tool:install codex",
        "tool:install opencode",
        "tool:install antigravity",
        "tool:install --list",
    ]
    assert result.returncode != 0
    assert "Harness configuration failed" in result.stdout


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
    assert '"/DROBOMATE_REF=$env:ROBOMATE_SHA"' in build
    assert "inputs.robomate_ref" not in resolve + build


def test_native_ci_compiles_with_the_artifact_workflows_nsis_version() -> None:
    pattern = r"(?m)^\s+choco install nsis --version=(\d+\.\d+\.\d+)\s"
    build = re.findall(pattern, BUILD.read_text(encoding="utf-8"))
    native = re.findall(pattern, NATIVE_TEST.read_text(encoding="utf-8"))
    assert len(build) == 1
    assert native == build


def test_wizard_uses_the_allowlisted_zlib_decoder() -> None:
    script = WIZARD.read_text(encoding="utf-8")
    assert re.findall(r"(?im)^\s*SetCompressor\s+(.+)$", script) == ["/SOLID zlib"]


def test_wizard_requires_and_passes_validated_pin() -> None:
    script = WIZARD.read_text(encoding="utf-8")
    build, install = script.split('Section "Install" SecInstall', 1)
    assert re.search(r"!ifndef ROBOMATE_REF\n\s*!error\b", build)
    assert re.search(r'!if "\$\{ref_check\}" != "x{40}"\n\s*!error\b', build)
    assert '!insertmacro SetSetupEnvironment "ROBOMATE_REF" "${ROBOMATE_REF}"' in install


def test_wizard_aborts_on_failed_setup() -> None:
    script = WIZARD.read_text(encoding="utf-8")
    _, launch = script.split("    nsExec::ExecToLog ", 1)
    assert "MSYSTEM=UCRT64 MSYS2_PATH_TYPE=inherit" in launch.splitlines()[0]
    assert re.search(
        r"Pop \$SETUP_EXIT\n\s+\$\{If\} \$SETUP_EXIT != 0\n"
        r'\s+SetErrorLevel 1\n\s+Abort "Setup failed',
        launch,
    )


def test_bootstrap_uv_matches_supported_installer_and_workspace_minimum() -> None:
    bootstrap = re.findall(
        r"(?m)^readonly bootstrap_uv_version=(\d+\.\d+\.\d+)$",
        SETUP.read_text(encoding="utf-8"),
    )
    assert len(bootstrap) == 1
    installer = (ROOT / "scripts" / "install-tool.py").read_text(encoding="utf-8")
    assert re.findall(r"(?m)^MINIMUM_UV = \((\d+), (\d+), (\d+)\)$", installer) == [
        tuple(bootstrap[0].split("."))
    ]
    workspace = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert workspace["tool"]["uv"]["required-version"] == f">={bootstrap[0]}"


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


def _job(workflow: str, name: str) -> str:
    body = workflow.split(f"\n  {name}:\n", 1)[1]
    return re.split(r"\n  [\w-]+:\n", body, maxsplit=1)[0]


def _run_blocks(workflow: str) -> list[str]:
    return re.findall(r"(?ms)^ +run: \|\n(.*?)(?=^ {0,6}\S|\Z)", workflow)


def test_publish_runs_only_for_a_published_release() -> None:
    workflow = PUBLISH.read_text(encoding="utf-8")
    events = workflow.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"(?m)^  ([\w-]+):", events) == ["release"]
    assert re.findall(r"(?m)^    types: (.+)$", events) == ["[published]"]


def test_publish_grants_write_only_to_the_upload_job() -> None:
    workflow = PUBLISH.read_text(encoding="utf-8")
    top = workflow.split("\njobs:\n", 1)[0]
    assert re.findall(r"(?m)^  contents:\s*(\S+)$", top) == ["read"]
    assert "permissions:" not in _job(workflow, "build")
    assert re.findall(r"(?m)^\s+contents:\s*(\S+)$", _job(workflow, "publish")) == ["write"]
    assert workflow.count("persist-credentials: false") == 2


def test_publish_pins_actions_by_commit() -> None:
    workflow = PUBLISH.read_text(encoding="utf-8")
    uses = re.findall(r"uses: ([^@\s]+)@(\S+)", workflow)
    assert {action for action, _ in uses} == {
        "actions/checkout",
        "actions/upload-artifact",
        "actions/download-artifact",
    }
    assert all(re.fullmatch(r"[0-9a-f]{40}", ref) for _, ref in uses)


def test_publish_pins_the_wizard_to_the_release_tags_commit() -> None:
    workflow = PUBLISH.read_text(encoding="utf-8")
    build = _job(workflow, "build")
    assert "ref: refs/tags/${{ github.event.release.tag_name }}" in build
    resolve = build.split("      - name: Resolve release commit and version", 1)[1]
    resolve, compile_ = resolve.split("      - name: Build installer", 1)
    assert "git -C release rev-parse --verify 'HEAD^{commit}'" in resolve
    assert '[[ "$sha" =~ ^[0-9a-f]{40}$ ]]' in resolve
    assert "ROBOMATE_SHA: ${{ steps.release.outputs.sha }}" in compile_
    assert '"/DROBOMATE_REF=$env:ROBOMATE_SHA"' in compile_
    assert re.findall(r"choco install nsis --version=(\S+)", build) == re.findall(
        r"choco install nsis --version=(\S+)", BUILD.read_text(encoding="utf-8")
    )


@pytest.mark.parametrize(
    ("tag", "accepted"),
    [
        ("v0.2.0", True),
        ("v0.10.3", True),
        ("v0.2.0-rc.1", True),
        ("v0.2", False),
        ("0.2.0", False),
        ("v0.2.0-beta", False),
        ("v0.2.0-rc.0", False),
        ("v01.2.0", False),
        ("installer-v0.2.0", False),
    ],
)
def test_publish_accepts_only_release_and_candidate_tags(tag: str, accepted: bool) -> None:
    workflow = PUBLISH.read_text(encoding="utf-8")
    pattern = re.findall(r'\[\[ "\$TAG" =~ (\S+) \]\]', workflow)
    assert len(pattern) == 1
    assert (re.fullmatch(pattern[0], tag) is not None) is accepted


def test_publish_never_creates_or_edits_a_release() -> None:
    workflow = PUBLISH.read_text(encoding="utf-8")
    commands = re.findall(r"\bgh\s+release\s+(\w+)", workflow)
    assert commands == ["upload"]
    assert "softprops/" not in workflow


def test_publish_keeps_release_text_out_of_scripts() -> None:
    workflow = PUBLISH.read_text(encoding="utf-8")
    blocks = _run_blocks(workflow)
    assert len(blocks) == 3
    for block in blocks:
        assert "${{" not in block
