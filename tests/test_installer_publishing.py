"""Static contract checks for the release publishing workflows."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
PUBLISH = "publish-installer"
CANDIDATE = "tag-release"


def _workflow(name: str) -> str:
    return (WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8")


def _job(workflow: str, name: str) -> str:
    body = workflow.split(f"\n  {name}:\n", 1)[1]
    return re.split(r"\n  [\w-]+:\n", body, maxsplit=1)[0]


def _runs(workflow: str) -> list[str]:
    return re.findall(r"(?ms)^ +run: \|\n(.*?)(?=^ {0,6}\S|\Z)", workflow)


def test_routes_owner_publications_and_candidate_pushes_to_separate_workflows() -> None:
    publish = _workflow(PUBLISH)
    candidate = _workflow(CANDIDATE)
    assert publish.split("\non:\n", 1)[1].split("\n\n", 1)[0] == (
        "  release:\n    types: [published]"
    )
    assert candidate.split("\non:\n", 1)[1].split("\n\n", 1)[0] == (
        "  push:\n    tags:\n      - 'v*-rc.*'"
    )
    assert "if: github.event.created" in _job(candidate, "check")
    assert re.findall(r"(?m)^    needs: (.+)$", _job(publish, "publish")) == ["build"]

    # GitHub suppresses release events caused by its workflow token. A
    # user publishing from an existing tag emits only the release trigger.
    create = _job(candidate, "publish")
    assert re.findall(r"(?m)^ +GH_TOKEN: (.+)$", create) == ["${{ github.token }}"]
    assert not re.search(r"(?m)^ +GITHUB_TOKEN:", create)


@pytest.mark.parametrize("name", [PUBLISH, CANDIDATE])
def test_permissions_actions_and_checkout(name: str) -> None:
    workflow = _workflow(name)
    assert re.findall(r"(?m)^permissions:\n((?:  [^\n]+\n)+)", workflow) == ["  contents: read\n"]
    assert re.findall(r"(?m)^    permissions:\n((?:      [^\n]+\n)+)", workflow) == [
        "      contents: write\n"
    ]
    assert "permissions:\n      contents: write\n" in _job(workflow, "publish")
    uses = re.findall(r"(?m)^\s*(?:- )?uses: (\S+)", workflow)
    assert {action.partition("@")[0] for action in uses} == {
        "actions/checkout",
        "actions/upload-artifact",
        "actions/download-artifact",
    }
    assert all(re.fullmatch(r"[\w/-]+@[0-9a-f]{40}", action) for action in uses)
    assert re.findall(r"(?m)^ +persist-credentials: (.+)$", workflow) == ["false"]


@pytest.mark.parametrize("name", [PUBLISH, CANDIDATE])
def test_builds_event_commit_with_manual_workflows_nsis_pin(name: str) -> None:
    build = _job(_workflow(name), "build")
    assert "ref: ${{ github.sha }}" in build
    resolve, compile_ = _runs(build)
    assert "git rev-parse --verify 'HEAD^{commit}'" in resolve
    assert '[[ "$sha" =~ ^[0-9a-f]{40}$ ]]' in resolve
    assert 'git cat-file -e "$sha:scripts/install-tool.py"' in resolve
    assert 'echo "sha=$sha" >> "$GITHUB_OUTPUT"' in resolve
    assert "ROBOMATE_SHA: ${{ steps.release.outputs.sha }}" in build
    assert '"/DROBOMATE_REF=$env:ROBOMATE_SHA"' in compile_
    assert 'Get-FileHash -Algorithm SHA256 "robomate-setup-$env:ROBOMATE_VERSION.exe"' in compile_
    pin = r"choco install nsis --version=(\S+)"
    assert re.findall(pin, compile_) == re.findall(pin, _workflow("build-installer")) == ["3.12.0"]


@pytest.mark.parametrize(
    ("name", "build_version", "publish_version"),
    [
        (PUBLISH, "steps.release.outputs.version", "needs.build.outputs.version"),
        (CANDIDATE, "needs.check.outputs.version", "needs.check.outputs.version"),
    ],
)
def test_hands_off_versioned_wizard(name: str, build_version: str, publish_version: str) -> None:
    workflow = _workflow(name)
    build = _job(workflow, "build")
    publish = _job(workflow, "publish")
    build_expr = "${{ " + build_version + " }}"
    publish_expr = "${{ " + publish_version + " }}"
    assert f"ROBOMATE_VERSION: {build_expr}" in build
    assert '"/DROBOMATE_VERSION=$env:ROBOMATE_VERSION"' in build
    assert f"name: robomate-setup-{build_expr}" in build
    assert f"path: installer/robomate-setup-{build_expr}.exe" in build
    assert f"name: robomate-setup-{publish_expr}" in publish
    assert f"EXE: robomate-setup-{publish_expr}.exe" in publish


@pytest.mark.parametrize(
    ("tag", "release_ok", "candidate_ok"),
    [
        ("v0.3.0", True, False),
        ("v0.3.0-rc.1", True, True),
        ("v1.23.4-rc.12", True, True),
        ("v01.3.0-rc.1", False, False),
        ("v0.03.0-rc.1", False, False),
        ("v0.3.00-rc.1", False, False),
        ("v0.3.0-rc.0", False, False),
        ("v0.3.0-rc.01", False, False),
        ("v0.3.0-rcX1", False, False),
        ("v0.3.0-rc.1-extra", False, False),
        ("v0.3.0-beta", False, False),
        ("v0.3", False, False),
    ],
)
def test_release_and_candidate_tag_formats(tag: str, release_ok: bool, candidate_ok: bool) -> None:
    for name, accepted in [(PUBLISH, release_ok), (CANDIDATE, candidate_ok)]:
        (pattern,) = re.findall(r'\[\[ "\$TAG" =~ (\S+) \]\]', _workflow(name))
        assert (re.fullmatch(pattern, tag) is not None) is accepted, name


def test_candidate_checks_for_existing_release_before_build_and_before_create() -> None:
    workflow = _workflow(CANDIDATE)
    (check,) = _runs(_job(workflow, "check"))
    invalid, existing, eligible = check.split("          fi\n")
    assert 'if ! [[ "$TAG" =~ ' in invalid
    assert invalid.rstrip().endswith("exit 0")
    assert 'if gh release view "$TAG" >/dev/null 2>&1; then' in existing
    assert existing.rstrip().endswith("exit 0")
    assert 'echo "version=${TAG#v}" >> "$GITHUB_OUTPUT"' in eligible
    assert "version: ${{ steps.check.outputs.version }}" in _job(workflow, "check")
    assert "needs: check\n    if: needs.check.outputs.version != ''" in _job(workflow, "build")

    publish = _job(workflow, "publish")
    assert "needs: [check, build]" in publish
    (create,) = _runs(publish)
    guard, command = create.split("          fi\n")
    assert 'if gh release view "$TAG" >/dev/null 2>&1; then' in guard
    assert guard.rstrip().endswith("exit 0")
    assert command.strip() == (
        'gh release create "$TAG" "$EXE" --verify-tag --prerelease --generate-notes --title "$TAG"'
    )


def test_release_writes_are_limited_to_upload_or_prerelease_creation() -> None:
    publish = _workflow(PUBLISH)
    candidate = _workflow(CANDIDATE)
    assert re.findall(r"\bgh\s+release\s+([\w-]+)", publish) == ["upload"]
    assert re.findall(r"\bgh\s+release\s+([\w-]+)", candidate) == ["view", "view", "create"]
    assert _runs(_job(publish, "publish"))[0].strip() == 'gh release upload "$TAG" "$EXE"'
    for workflow in (publish, candidate):
        assert "--clobber" not in workflow
        assert not re.search(r"\bgit\s+(push|tag)\b", workflow)


@pytest.mark.parametrize(
    ("name", "tag_source", "scripts"),
    [(PUBLISH, "github.event.release.tag_name", 3), (CANDIDATE, "github.ref_name", 4)],
)
def test_scripts_receive_tags_through_env(name: str, tag_source: str, scripts: int) -> None:
    workflow = _workflow(name)
    assert re.findall(r"(?m)^ +TAG: (.+)$", workflow) == ["${{ " + tag_source + " }}"] * 2
    blocks = _runs(workflow)
    assert len(blocks) == scripts
    assert len(re.findall(r"(?m)^ +(?:- )?run:", workflow)) == scripts
    assert all("${{" not in block for block in blocks)
