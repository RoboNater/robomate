"""Static checks for the Tag Release workflow (a release from a pushed version tag)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
TAG_RELEASE = WORKFLOWS / "tag-release.yml"
BUILD = WORKFLOWS / "build-installer.yml"


def _workflow() -> str:
    return TAG_RELEASE.read_text(encoding="utf-8")


def _job(workflow: str, name: str) -> str:
    body = workflow.split(f"\n  {name}:\n", 1)[1]
    return re.split(r"\n  [\w-]+:\n", body, maxsplit=1)[0]


def _run_blocks(workflow: str) -> list[str]:
    return re.findall(r"(?ms)^ +run: \|\n(.*?)(?=^ {0,6}\S|\Z)", workflow)


def test_runs_only_for_pushed_version_tags() -> None:
    events = _workflow().split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"(?m)^  ([\w-]+):", events) == ["push"]
    assert re.findall(r"(?m)^    ([\w-]+):", events) == ["tags"]
    assert re.findall(r"(?m)^      - '(.+)'$", events) == ["v*"]


def test_grants_write_only_to_the_publish_job() -> None:
    workflow = _workflow()
    top = workflow.split("\njobs:\n", 1)[0]
    assert re.findall(r"(?m)^  contents:\s*(\S+)$", top) == ["read"]
    assert "permissions:" not in _job(workflow, "check")
    assert "permissions:" not in _job(workflow, "build")
    assert re.findall(r"(?m)^\s+contents:\s*(\S+)$", _job(workflow, "publish")) == ["write"]
    assert "persist-credentials: false" in _job(workflow, "build")


def test_pins_actions_by_commit() -> None:
    uses = re.findall(r"uses: ([^@\s]+)@(\S+)", _workflow())
    assert {action for action, _ in uses} == {
        "actions/checkout",
        "actions/upload-artifact",
        "actions/download-artifact",
    }
    assert all(re.fullmatch(r"[0-9a-f]{40}", ref) for _, ref in uses)


def test_pins_the_wizard_to_the_tags_commit() -> None:
    build = _job(_workflow(), "build")
    resolve, compile_ = build.split("      - name: Build installer", 1)
    assert "git rev-parse --verify 'HEAD^{commit}'" in resolve
    assert '[[ "$sha" =~ ^[0-9a-f]{40}$ ]]' in resolve
    assert "ROBOMATE_SHA: ${{ steps.release.outputs.sha }}" in compile_
    assert '"/DROBOMATE_REF=$env:ROBOMATE_SHA"' in compile_
    pattern = r"choco install nsis --version=(\S+)"
    assert re.findall(pattern, build) == re.findall(pattern, BUILD.read_text(encoding="utf-8"))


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
def test_accepts_only_release_and_candidate_tags(tag: str, accepted: bool) -> None:
    pattern = re.findall(r'\[\[ "\$TAG" =~ (\S+) \]\]', _workflow())
    assert len(pattern) == 1
    assert (re.fullmatch(pattern[0], tag) is not None) is accepted


def test_leaves_an_existing_release_alone() -> None:
    workflow = _workflow()
    check = _job(workflow, "check")
    assert 'if gh release view "$TAG"' in check
    assert 'echo "create=false" >> "$GITHUB_OUTPUT"' in check
    assert "if: needs.check.outputs.create == 'true'" in _job(workflow, "build")


def test_candidates_become_prereleases() -> None:
    workflow = _workflow()
    assert 'if [[ "$TAG" == *-rc.* ]]; then' in _job(workflow, "check")
    publish = _job(workflow, "publish")
    assert "PRERELEASE: ${{ needs.check.outputs.prerelease }}" in publish
    assert re.search(
        r'if \[\[ "\$PRERELEASE" == true \]\]; then\n\s+flags\+=\(--prerelease\)', publish
    )


def test_only_views_creates_or_uploads_releases() -> None:
    commands = set(re.findall(r"\bgh\s+release\s+(\w+)", _workflow()))
    assert commands == {"view", "create", "upload"}
    assert "--verify-tag" in _job(_workflow(), "publish")


def test_keeps_tag_text_out_of_scripts() -> None:
    blocks = _run_blocks(_workflow())
    assert len(blocks) == 4
    for block in blocks:
        assert "${{" not in block
