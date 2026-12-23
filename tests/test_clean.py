"""Operator cleanup exercises real git worktrees in disposable repositories."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import robomate.clean as cleanup
import robomate.cli as cli
from agent_hub_common import doctor_cleanup
from agent_hub_common.discovery import (
    Binding,
    Repository,
    checkout_git_dir,
    read_binding,
    resolve_repository,
    write_binding,
)
from agent_hub_common.registry import register
from forge_cli import install_forge_shim
from test_worktrees import _git, make_manager, make_repo

MERGED_ON_FORGE = cleanup.merged_on_forge


@pytest.fixture
def cleanup_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = make_repo(tmp_path)
    manager, _, _ = make_manager(root, tmp_path)
    write_binding(
        checkout_git_dir(root),
        Binding(
            "owner", manager.hub_id, manager.hub_name, root, manager.state_dir, manager.token_file
        ),
    )
    operator = tmp_path / "operator"
    operator.write_text("operator-token", encoding="utf-8")
    operator.chmod(0o600)
    monkeypatch.setenv("ROBOMATE_OPERATOR_TOKEN_FILE", str(operator))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-app-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "app-data"))
    for key in ("ROBOMATE_HUB_URL", "ROBOMATE_TOKEN", "ROBOMATE_TOKEN_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(root)
    # This fixture's example origin is deliberately not a real forge project.
    # Tests for the CLI's forge adapter below supply explicit JSON responses.
    monkeypatch.setattr(cleanup, "merged_on_forge", lambda repo, branch, head: False)
    return root


def clean(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", ["robomate", "clean", *args])
    cli.main()


def test_clean_removes_only_selected_agents_and_merged_branches_keeps_state(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = cleanup_repo
    manager, _, common = make_manager(root, tmp_path)
    path, _ = manager.ensure("bob")
    other, _, _ = make_manager(root, tmp_path, hub="other")
    other_path, _ = other.ensure("bob")
    branch = "robomate/repo/bob/done"
    _git(path, "switch", "--no-track", "-c", branch)
    for name in ("robomate/other/bob/done", "operator-branch"):
        _git(root, "branch", name)
    unfinished = "robomate/repo/bob/unfinished"
    _git(root, "branch", unfinished)
    _git(root, "switch", unfinished)
    _git(
        root,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "unfinished",
    )
    _git(root, "switch", "main")
    report = manager.state_dir / "runs" / "report.md"
    report.parent.mkdir()
    report.write_bytes(b"history\n")
    manager.token_file.write_bytes(b"bearer\n")
    clean(monkeypatch, "--safe")
    assert not path.exists() and other_path.is_dir() and root.is_dir()
    branches = _git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    assert branch not in branches.splitlines()
    assert unfinished in branches.splitlines()
    assert "robomate/other/bob/done" in branches.splitlines()
    assert "operator-branch" in branches.splitlines()
    assert report.read_bytes() == b"history\n"
    assert manager.token_file.read_bytes() == b"bearer\n"
    assert "Removed agent worktree" in capsys.readouterr().out
    assert "robomate hub other" in _git(root, "worktree", "list", "--porcelain")
    assert common.is_dir()


@pytest.mark.parametrize("change", ["untracked", "staged", "unstaged", "unpushed", "detached"])
def test_safe_refuses_work_and_keeps_its_lock(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str,
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    if change in ("unpushed", "detached"):
        if change == "unpushed":
            _git(path, "switch", "-c", "robomate/repo/bob/wip")
        _git(
            path,
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "unpublished",
        )
    else:
        (path / "work.txt").write_text("keep", encoding="utf-8")
        if change != "untracked":
            _git(path, "add", "work.txt")
        if change == "unstaged":
            _git(
                path,
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@example.com",
                "commit",
                "-m",
                "published",
            )
            _git(path, "update-ref", "refs/remotes/origin/work", "HEAD")
            (path / "work.txt").write_text("changed", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        clean(monkeypatch, "--safe")
    assert exc.value.code == 1 and path.is_dir()
    output = capsys.readouterr()
    assert (
        "unpushed commits" if change in ("unpushed", "detached") else "uncommitted changes"
    ) in output.err
    assert "locked robomate hub repo" in _git(cleanup_repo, "worktree", "list", "--porcelain")


@pytest.mark.parametrize("selector", [None, "repo", "hub-repo", "checkout"])
def test_clean_reports_orphans_when_state_has_been_removed(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    selector: str | None,
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    shutil.rmtree(manager.state_dir)
    arguments = (
        []
        if selector is None
        else ["--hub", str(cleanup_repo) if selector == "checkout" else selector]
    )
    clean(monkeypatch, *arguments)
    assert not path.exists() and not manager.state_dir.exists()
    assert "Orphaned agent worktree" in capsys.readouterr().out


def test_clean_requires_operator_credential(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    monkeypatch.setenv("ROBOMATE_OPERATOR_TOKEN_FILE", str(tmp_path / "missing"))
    with pytest.raises(SystemExit) as exc:
        clean(monkeypatch)
    assert exc.value.code == 1 and path.is_dir()


def test_clean_refuses_live_or_starting_hub(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    with cli._hub_lock(manager.state_dir), pytest.raises(SystemExit) as exc:
        clean(monkeypatch)
    assert exc.value.code == 1 and path.is_dir()


def test_clean_keeps_worktree_with_foreign_lock(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    _git(cleanup_repo, "worktree", "unlock", str(path))
    _git(cleanup_repo, "worktree", "lock", "--reason", "operator hold", str(path))
    (path / "dirty.txt").write_text("work", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        clean(monkeypatch)
    assert exc.value.code == 1 and path.is_dir()
    assert "locked operator hold" in _git(cleanup_repo, "worktree", "list", "--porcelain")
    output = capsys.readouterr().out
    assert "worktree has another lock: operator hold" in output
    assert "Unpublished work" not in output


def test_safe_removes_published_worktree_but_retains_unmerged_branch(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    branch = "robomate/repo/bob/published"
    _git(path, "switch", "-c", branch)
    _git(
        path,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "published",
    )
    _git(path, "update-ref", f"refs/remotes/origin/{branch}", "HEAD")
    clean(monkeypatch, "--safe")
    assert not path.exists()
    assert branch in _git(cleanup_repo, "branch", "--format=%(refname:short)").splitlines()


def test_safe_keeps_orphan_with_uncommitted_work(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    (path / "untracked.txt").write_text("work", encoding="utf-8")
    shutil.rmtree(manager.state_dir)
    with pytest.raises(SystemExit) as exc:
        clean(monkeypatch, "--safe")
    assert exc.value.code == 1 and path.is_dir()
    assert not manager.state_dir.exists()
    assert "Orphaned agent worktree" in capsys.readouterr().out


def test_failed_git_removal_restores_the_hub_lock(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import robomate.clean as cleanup

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    original = cleanup.git

    def refuse_remove(repo: Repository, *args: str, cwd: Path | None = None) -> str:
        if args[:2] == ("worktree", "remove"):
            raise RuntimeError("removal refused")
        return original(repo, *args, cwd=cwd)

    monkeypatch.setattr(cleanup, "git", refuse_remove)
    with pytest.raises(SystemExit) as exc:
        clean(monkeypatch)
    assert exc.value.code == 1 and path.is_dir()
    assert "locked robomate hub repo" in _git(cleanup_repo, "worktree", "list", "--porcelain")


@pytest.mark.parametrize("selector", ["repo", "hub-repo", "checkout"])
def test_orphan_can_be_selected_from_outside_a_checkout(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selector: str,
) -> None:
    manager, _, common = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    register(
        {
            "hub_id": manager.hub_id,
            "name": "repo",
            "checkout": str(cleanup_repo),
            "git_common_dir": str(common),
            "state_dir": str(manager.state_dir),
            "pid": None,
        }
    )
    shutil.rmtree(manager.state_dir)
    monkeypatch.chdir(tmp_path)
    clean(monkeypatch, "--hub", str(cleanup_repo) if selector == "checkout" else selector)
    assert not path.exists() and not manager.state_dir.exists()


def test_orphan_with_live_registered_process_is_refused(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _, common = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    register(
        {
            "hub_id": manager.hub_id,
            "name": "repo",
            "checkout": str(cleanup_repo),
            "git_common_dir": str(common),
            "state_dir": str(manager.state_dir),
            "pid": os.getpid(),
        }
    )
    shutil.rmtree(manager.state_dir)
    with pytest.raises(SystemExit) as exc:
        clean(monkeypatch)
    assert exc.value.code == 1 and path.is_dir()


def test_clean_never_chooses_between_same_named_orphans(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _, common = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    # The registry can have the same name in different repositories. Even if
    # only this checkout's binding can be read, --hub must not silently pick it.
    for hub_id, git_common in ((manager.hub_id, common), ("other-id", tmp_path / "elsewhere")):
        register(
            {
                "hub_id": hub_id,
                "name": "repo",
                "checkout": str(cleanup_repo),
                "git_common_dir": str(git_common),
                "state_dir": str(manager.state_dir),
                "pid": None,
            }
        )
    shutil.rmtree(manager.state_dir)
    with pytest.raises(SystemExit) as exc:
        clean(monkeypatch, "--hub", "repo")
    assert exc.value.code == 1 and path.is_dir()


@pytest.mark.parametrize("detached", [False, True])
def test_squash_merged_exact_head_is_removed_even_without_remote_tracking_ref(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    detached: bool,
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    branch = "robomate/repo/bob/squashed"
    _git(path, "switch", "--no-track", "-c", branch)
    (path / "feature").write_text("feature", encoding="utf-8")
    _git(path, "add", "feature")
    _git(path, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "feature")
    head = _git(path, "rev-parse", "HEAD")
    _git(cleanup_repo, "merge", "--squash", branch)
    _git(
        cleanup_repo,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-m",
        "squash",
    )
    _git(cleanup_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    if detached:
        _git(path, "switch", "--detach", head)
    monkeypatch.setattr(
        cleanup, "merged_on_forge", lambda repo, candidate, tip: candidate == branch and tip == head
    )
    clean(monkeypatch, "--safe")
    assert not path.exists()
    assert branch not in _git(cleanup_repo, "branch", "--format=%(refname:short)").splitlines()


def test_commit_beyond_merged_pr_head_is_unpublished_and_kept(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    branch = "robomate/repo/bob/newer"
    _git(path, "switch", "--no-track", "-c", branch)
    merged_head = _git(path, "rev-parse", "HEAD")
    _git(
        path,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "new unpublished work",
    )
    monkeypatch.setattr(
        cleanup,
        "merged_on_forge",
        lambda repo, candidate, tip: candidate == branch and tip == merged_head,
    )
    with pytest.raises(SystemExit) as exc:
        clean(monkeypatch, "--safe")
    assert exc.value.code == 1 and path.is_dir()
    assert branch in _git(cleanup_repo, "branch", "--format=%(refname:short)").splitlines()


@pytest.mark.parametrize("forge", ["github", "gitlab"])
@pytest.mark.parametrize(
    "case",
    [
        "exact",
        "head",
        "branch",
        "base",
        "state",
        "ambiguous",
        "missing-merge",
        "unfetched-merge",
        "invalid-json",
        "cli-fails",
    ],
)
def test_forge_proof_requires_exact_branch_head_base_and_reachable_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forge: str,
    case: str,
) -> None:
    root = make_repo(tmp_path)
    repo = replace(resolve_repository(root), forge=forge)
    if forge == "gitlab":
        repo = replace(repo, origin="git@gitlab.example:team/repo.git")
    branch = "robomate/repo/bob/squashed"
    head = "a" * 40
    merge_sha = _git(root, "rev-parse", "HEAD")
    cli_gh = "/tools/gh"
    cli_glab = "/tools/glab"
    if forge == "github":
        row: dict[str, Any] = {
            "state": "MERGED",
            "headRefName": branch,
            "headRefOid": head,
            "baseRefName": "main",
            "mergeCommit": {"oid": merge_sha},
        }
        keys = {
            "head": "headRefOid",
            "branch": "headRefName",
            "base": "baseRefName",
            "state": "state",
        }
        merge_key = "mergeCommit"
    else:
        row = {
            "state": "merged",
            "source_branch": branch,
            "sha": head,
            "target_branch": "main",
            "merge_commit_sha": merge_sha,
        }
        keys = {"head": "sha", "branch": "source_branch", "base": "target_branch", "state": "state"}
        merge_key = "merge_commit_sha"
    if case in keys:
        row[keys[case]] = "wrong"
    if case == "missing-merge":
        row.pop(merge_key)
    if case == "unfetched-merge":
        row[merge_key] = {"oid": "b" * 40} if forge == "github" else "b" * 40
    payload = json.dumps([row, row] if case == "ambiguous" else [row])
    if case == "invalid-json":
        payload = "not JSON"
    run = subprocess.run

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[0] in ("gh", "glab"):
            raise AssertionError(f"forge CLI invoked by bare name {command[0]!r}")
        if command[0] not in (cli_gh, cli_glab):
            return run(command, **kwargs)
        if forge == "github":
            assert command[:3] == [cli_gh, "pr", "list"]
            assert "https://github.com/example/repo" in command
            assert command[command.index("--head") + 1] == branch
        else:
            assert command[:4] == [cli_glab, "api", "--hostname", "gitlab.example"]
            assert "projects/team%2Frepo/merge_requests?" in command[4]
            assert "source_branch=robomate%2Frepo%2Fbob%2Fsquashed" in command[4]
        return subprocess.CompletedProcess(
            command, 1 if case == "cli-fails" else 0, stdout=payload, stderr=""
        )

    monkeypatch.setattr(shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert MERGED_ON_FORGE(repo, branch, head) is (case == "exact")


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_merged_on_forge_returns_false_when_forge_cli_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, forge: str
) -> None:
    """A missing executable keeps the old False result without starting a child."""

    root = make_repo(tmp_path)
    repo = replace(resolve_repository(root), forge=forge)
    if forge == "gitlab":
        repo = replace(repo, origin="git@gitlab.example:team/repo.git")

    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no forge query should run when shutil.which finds nothing")

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(subprocess, "run", fail)
    assert MERGED_ON_FORGE(repo, "robomate/repo/bob/squashed", "a" * 40) is False


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_merged_on_forge_runs_the_cmd_shim_resolved_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, forge: str
) -> None:
    """#1051: a .cmd shim on PATH proves the merge by its resolved path."""

    root = make_repo(tmp_path)
    repo = replace(resolve_repository(root), forge=forge)
    if forge == "gitlab":
        repo = replace(repo, origin="git@gitlab.example:team/repo.git")
    branch = "robomate/repo/bob/squashed"
    head = "a" * 40
    merge_sha = _git(root, "rev-parse", "HEAD")
    if forge == "github":
        program = "gh"
        row: dict[str, Any] = {
            "state": "MERGED",
            "headRefName": branch,
            "headRefOid": head,
            "baseRefName": "main",
            "mergeCommit": {"oid": merge_sha},
        }
    else:
        program = "glab"
        row = {
            "state": "merged",
            "source_branch": branch,
            "sha": head,
            "target_branch": "main",
            "merge_commit_sha": merge_sha,
        }
    bin_dir = tmp_path / "bin"
    shim = install_forge_shim(bin_dir, program, f"print({json.dumps([row])!r})\n")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    real_run = subprocess.run
    seen: list[list[str]] = []

    def spy(command: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(list(command))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    assert MERGED_ON_FORGE(repo, branch, head) is True
    forge_calls = [command for command in seen if Path(command[0]).name != "git"]
    assert len(forge_calls) == 1
    assert Path(forge_calls[0][0]).resolve() == shim.resolve()


def test_safe_branch_pruning_uses_full_refs_even_when_a_tag_has_the_same_name(
    cleanup_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    branch = "robomate/repo/bob/merged"
    unrelated = f"heads/{branch}"
    _git(cleanup_repo, "branch", branch)
    _git(cleanup_repo, "branch", unrelated)
    _git(cleanup_repo, "tag", branch)
    clean(monkeypatch, "--safe")
    refs = _git(cleanup_repo, "for-each-ref", "--format=%(refname)").splitlines()
    assert f"refs/heads/{branch}" not in refs
    assert f"refs/heads/{unrelated}" in refs
    assert f"refs/tags/{branch}" in refs


def test_safe_branch_advance_after_merge_proof_is_never_deleted(
    cleanup_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    branch = "robomate/repo/bob/merged"
    _git(cleanup_repo, "branch", branch)
    tree = _git(cleanup_repo, "rev-parse", "HEAD^{tree}")
    newer = _git(
        cleanup_repo,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit-tree",
        tree,
        "-p",
        "HEAD",
        "-m",
        "new unpushed work",
    )
    original = cleanup.git

    def advance_before_delete(repo: Repository, *args: str, cwd: Path | None = None) -> str:
        if args[:2] == ("update-ref", "-d"):
            _git(cleanup_repo, "update-ref", f"refs/heads/{branch}", newer)
        return original(repo, *args, cwd=cwd)

    monkeypatch.setattr(cleanup, "git", advance_before_delete)
    with pytest.raises(SystemExit) as exc:
        clean(monkeypatch, "--safe")
    assert exc.value.code == 1
    assert _git(cleanup_repo, "rev-parse", f"refs/heads/{branch}") == newer


def test_default_removes_dirty_worktree_and_prints_recovery(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    head = _git(path, "rev-parse", "HEAD")
    (path / "work.txt").write_text("unpublished", encoding="utf-8")
    clean(monkeypatch)
    assert not path.exists()
    output = capsys.readouterr().out
    assert f"Unpublished work in worktree {path}: HEAD {head}" in output
    assert "uncommitted changes are removed with the worktree and are not in that commit" in output
    assert "before git gc runs" in output
    assert f"Removed agent worktree: {path}" in output


def test_default_removes_unpushed_detached_worktree_and_prints_recovery(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    _git(
        path,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "unpublished",
    )
    head = _git(path, "rev-parse", "HEAD")
    clean(monkeypatch)
    assert not path.exists()
    output = capsys.readouterr().out
    assert f"Unpublished work in worktree {path}: HEAD {head}" in output
    assert "Commits reachable from it can be recovered" in output
    assert "uncommitted changes" not in output


def test_default_deletes_unmerged_agent_branch_and_prints_recovery(
    cleanup_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    branch = "robomate/repo/bob/unmerged"
    _git(cleanup_repo, "switch", "--no-track", "-c", branch)
    _git(
        cleanup_repo,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "unmerged",
    )
    head = _git(cleanup_repo, "rev-parse", "HEAD")
    _git(cleanup_repo, "switch", "main")
    clean(monkeypatch)
    assert branch not in _git(cleanup_repo, "branch", "--format=%(refname:short)").splitlines()
    output = capsys.readouterr().out
    assert f"Unpublished work in branch {branch}: HEAD {head}" in output
    assert "Commits reachable from it can be recovered" in output
    assert f"Removed agent branch: {branch}" in output


def test_default_never_deletes_a_remote_branch(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The guard holds against a real remote, not just a remote-tracking ref."""

    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(cleanup_repo, "remote", "set-url", "origin", str(origin))
    branch = "robomate/repo/bob/published"
    _git(cleanup_repo, "switch", "--no-track", "-c", branch)
    _git(
        cleanup_repo,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "published",
    )
    head = _git(cleanup_repo, "rev-parse", "HEAD")
    _git(cleanup_repo, "push", "origin", f"{branch}:refs/heads/{branch}")
    _git(cleanup_repo, "fetch", "origin")
    _git(cleanup_repo, "switch", "main")
    clean(monkeypatch)
    assert branch not in _git(cleanup_repo, "branch", "--format=%(refname:short)").splitlines()
    assert _git(cleanup_repo, "ls-remote", "origin", f"refs/heads/{branch}").split() == [
        head,
        f"refs/heads/{branch}",
    ]
    assert f"Unpublished work in branch {branch}" not in capsys.readouterr().out


def test_default_branch_removal_falls_back_when_a_remote_ref_is_unreadable(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, common = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    branch = "robomate/repo/bob/unreadable"
    _git(cleanup_repo, "branch", branch)
    head = _git(cleanup_repo, "rev-parse", f"refs/heads/{branch}")
    _git(path, "switch", "--detach", head)
    broken = common / "refs" / "remotes" / "origin" / "broken"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("1" * 40 + "\n", encoding="utf-8")
    clean(monkeypatch)
    assert not path.exists()
    assert branch not in _git(cleanup_repo, "branch", "--format=%(refname:short)").splitlines()
    output = capsys.readouterr().out
    assert f"Unpublished work in branch {branch}: HEAD {head}" in output
    assert f"Removed agent branch: {branch}" in output


def test_default_keeps_the_current_working_directory(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    monkeypatch.chdir(path)
    with pytest.raises(SystemExit) as exc:
        clean(monkeypatch)
    assert exc.value.code == 1 and path.is_dir()
    assert "cannot remove the current working directory" in capsys.readouterr().err


@pytest.mark.parametrize("source", ["selected", "agent"])
@pytest.mark.parametrize("kind", ["state", "token"])
def test_clean_keeps_worktree_containing_hub_state_or_credentials(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
    kind: str,
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    # Only the named role's record points inside the worktree; the other path
    # stays outside, so one guard alone has to protect the worktree.
    protected = path / f"nested-{kind}"
    if kind == "state":
        protected.mkdir()
    else:
        protected.write_text("bearer\n", encoding="utf-8")
    state = protected if kind == "state" else manager.state_dir
    token = protected if kind == "token" else manager.token_file
    if source == "selected":
        # The selected hub's own record is the owner binding on the checkout;
        # the agent binding still points outside.
        write_binding(
            checkout_git_dir(cleanup_repo),
            Binding("owner", manager.hub_id, manager.hub_name, cleanup_repo, state, token),
        )
    else:
        binding = read_binding(checkout_git_dir(path))
        assert binding is not None
        write_binding(checkout_git_dir(path), replace(binding, state_dir=state, token_file=token))
    with pytest.raises(SystemExit) as exc:
        clean(monkeypatch)
    assert exc.value.code == 1 and path.is_dir()
    assert "worktree contains hub state or credentials" in capsys.readouterr().err


def test_default_keeps_another_hubs_worktree(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    other, _, _ = make_manager(cleanup_repo, tmp_path, hub="other")
    other_path, _ = other.ensure("bob")
    clean(monkeypatch)
    assert not path.exists() and other_path.is_dir()
    assert "Removed agent worktree" in capsys.readouterr().out


def test_recovery_notice_is_flushed_before_removal(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    head = _git(path, "rev-parse", "HEAD")
    (path / "work.txt").write_text("unpublished", encoding="utf-8")
    printed: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    original = cleanup.git

    def record_removal(repo: Repository, *args: str, cwd: Path | None = None) -> str:
        if args[:2] == ("worktree", "remove"):
            assert printed, "removal started before the recovery notice was printed"
        return original(repo, *args, cwd=cwd)

    def record_print(*args: Any, **kwargs: Any) -> None:
        printed.append((args, kwargs))

    monkeypatch.setattr(cleanup, "git", record_removal)
    monkeypatch.setattr(cleanup, "print", record_print, raising=False)
    clean(monkeypatch)
    notice, options = next(
        (args, kwargs) for args, kwargs in printed if args and "Unpublished work" in str(args[0])
    )
    assert options.get("flush") is True
    assert f"HEAD {head}" in notice[0]
    assert "before git gc runs" in notice[0]


def test_safe_accepts_proven_head_with_a_broken_remote_tracking_ref(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _, common = make_manager(cleanup_repo, tmp_path)
    path, _ = manager.ensure("bob")
    branch = "robomate/repo/bob/merged"
    _git(cleanup_repo, "branch", branch)
    _git(path, "switch", "--detach", _git(cleanup_repo, "rev-parse", f"refs/heads/{branch}"))
    # A loose ref that names no object makes `rev-list --remotes` fail; the
    # merge proof for HEAD must short-circuit that walk in safe mode.
    broken = common / "refs" / "remotes" / "origin" / "broken"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("1" * 40 + "\n", encoding="utf-8")
    clean(monkeypatch, "--safe")
    assert not path.exists()
    assert branch not in _git(cleanup_repo, "branch", "--format=%(refname:short)").splitlines()


def _record_area(
    state: Path,
    agent: str,
    run_id: str,
    hub_id: str,
    *,
    lane: Path | None = None,
    cache: Path | None = None,
    launcher_pid: int | None = None,
    pid: int | None = None,
    ended: bool = True,
    log_name: str | None = None,
) -> None:
    """Write the launch row the launcher uses to record an agent's temp areas."""

    sessions = state / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    row: dict[str, Any] = {"event": "start", "agent": agent, "hub_id": hub_id, "run_id": run_id}
    if lane is not None:
        row["lane_tmp_dir"] = str(lane)
    if cache is not None:
        row["uv_cache_dir"] = str(cache)
    if launcher_pid is not None:
        row["launcher_pid"] = launcher_pid
    if pid is not None:
        row["pid"] = pid
    with (sessions / (log_name or f"{agent}.jsonl")).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row) + "\n")
        if ended:
            end: dict[str, Any] = {
                "event": "exit",
                "agent": agent,
                "hub_id": hub_id,
                "run_id": run_id,
            }
            if pid is not None:
                end["pid"] = pid
            stream.write(json.dumps(end) + "\n")


def _write_manifest(state: Path, run_id: str, hub_id: str, status: str = "done") -> None:
    run_dir = state / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(
        json.dumps({"run_id": run_id, "status": status, "hub": {"hub_id": hub_id}}),
        encoding="utf-8",
    )


def _make_dir(path: Path) -> Path:
    path.mkdir(parents=True)
    (path / "scratch.txt").write_text("scratch\n", encoding="utf-8")
    return path


def _make_directory_link(link: Path, target: Path) -> None:
    """Create a symlink, or a native Windows junction when that privilege is absent."""

    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError as exc:
        if os.name != "nt" or getattr(exc, "winerror", None) != 1314:
            raise
    created = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
    )
    if created.returncode != 0:
        pytest.skip("Windows symlink privilege or junction support required")


def _is_directory_link(path: Path) -> bool:
    return path.is_symlink() or (os.name == "nt" and os.path.isjunction(path))


def test_clean_removes_recorded_temp_areas_and_empty_lane_run_parents(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    state = manager.state_dir
    default_run = "20261210_aaaa1111"
    lane_run = "20261210_bbbb2222"
    run_dir = tmp_path / "operator-run"
    default_lane = _make_dir(run_dir / "tmp" / "bob")
    default_cache = _make_dir(default_lane / "uv-cache")
    lane_root = tmp_path / "lane-root"
    lane_dir = _make_dir(lane_root / lane_run / "bob")
    lane_cache = _make_dir(run_dir / "tmp" / "charlie" / "uv-cache")
    real_cache = _make_dir(tmp_path / "real-uv-cache")
    monkeypatch.setenv("UV_CACHE_DIR", str(real_cache))
    _write_manifest(state, default_run, manager.hub_id)
    _write_manifest(state, lane_run, manager.hub_id)
    _record_area(state, "bob", default_run, manager.hub_id, lane=default_lane, cache=default_cache)
    # An archived log for another harness still records an area this hub made.
    _record_area(
        state,
        "charlie",
        lane_run,
        manager.hub_id,
        lane=lane_dir,
        cache=lane_cache,
        log_name="charlie.1.jsonl",
    )

    clean(monkeypatch)

    out = capsys.readouterr().out
    assert not default_lane.exists() and not default_cache.exists()
    assert not lane_dir.exists() and not lane_cache.exists()
    assert not (lane_root / lane_run).exists()
    assert lane_root.is_dir()
    assert real_cache.is_dir() and (real_cache / "scratch.txt").is_file()
    assert f"Removed agent lane tmp directory: {default_lane}" in out
    assert f"Removed agent uv cache: {default_cache}" in out
    assert f"Removed agent lane tmp directory: {lane_dir}" in out
    assert f"Removed agent uv cache: {lane_cache}" in out
    assert f"Removed empty lane tmp run directory: {lane_root / lane_run}" in out


def test_safe_still_removes_recorded_temp_areas(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_cccc3333"
    lane = _make_dir(tmp_path / "safe-lane")
    cache = _make_dir(tmp_path / "safe-cache")
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, lane=lane, cache=cache)

    clean(monkeypatch, "--safe")

    assert not lane.exists() and not cache.exists()
    assert f"Removed agent lane tmp directory: {lane}" in capsys.readouterr().out


def test_clean_skips_an_area_whose_launcher_is_still_running(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_dddd4444"
    lane = _make_dir(tmp_path / "live-lane")
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(
        manager.state_dir,
        "bob",
        run_id,
        manager.hub_id,
        lane=lane,
        launcher_pid=os.getpid(),
        pid=os.getpid(),
        ended=False,
    )

    clean(monkeypatch)

    assert lane.is_dir()
    assert f"Skipped {lane}: its agent launcher is still running" in capsys.readouterr().out


def test_clean_skips_an_unfinished_or_unprovable_run(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    running_run = "20261210_eeee5555"
    missing_run = "20261210_ffff6666"
    running_lane = _make_dir(tmp_path / "active-lane")
    missing_lane = _make_dir(tmp_path / "missing-lane")
    _write_manifest(manager.state_dir, running_run, manager.hub_id, status="active")
    _record_area(manager.state_dir, "bob", running_run, manager.hub_id, lane=running_lane)
    _record_area(manager.state_dir, "bob", missing_run, manager.hub_id, lane=missing_lane)

    clean(monkeypatch)

    out = capsys.readouterr().out
    assert running_lane.is_dir() and missing_lane.is_dir()
    assert f"Skipped {running_lane}: run {running_run} is not finished (status active)" in out
    assert (
        f"Skipped {missing_lane}: run {missing_run} has no manifest, so it cannot be shown "
        "finished" in out
    )


def test_clean_refuses_a_recorded_path_that_is_a_symlink(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_abcd7777"
    target = _make_dir(tmp_path / "outside")
    link = tmp_path / "linked-lane"
    _make_directory_link(link, target)
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, lane=link)

    clean(monkeypatch)

    assert _is_directory_link(link)
    assert target.is_dir() and (target / "scratch.txt").is_file()
    assert f"Refused {link}: recorded path is a symlink or junction" in capsys.readouterr().out


def test_clean_does_not_follow_a_symlink_inside_an_area(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_abcd8888"
    outside = _make_dir(tmp_path / "outside")
    lane = _make_dir(tmp_path / "lane")
    _make_directory_link(lane / "escape", outside)
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, lane=lane)

    clean(monkeypatch)

    assert not lane.exists()
    assert outside.is_dir() and (outside / "scratch.txt").is_file()


def test_clean_refuses_shared_caches_the_lane_root_and_cross_agent_paths(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    state = manager.state_dir
    run_id = "20261210_abcd9999"
    lane_root = tmp_path / "lane-root"
    lane_dir = _make_dir(lane_root / run_id / "bob")
    real_cache = _make_dir(tmp_path / "real-uv-cache")
    monkeypatch.setenv("UV_CACHE_DIR", str(real_cache))
    shared = _make_dir(tmp_path / "shared")
    charlie_lane = _make_dir(shared / "charlie")
    _write_manifest(state, run_id, manager.hub_id)
    _record_area(state, "bob", run_id, manager.hub_id, lane=lane_dir)
    _record_area(state, "bob", run_id, manager.hub_id, lane=lane_root, cache=real_cache)
    _record_area(state, "bob", run_id, manager.hub_id, lane=shared)
    _record_area(state, "charlie", run_id, manager.hub_id, lane=charlie_lane)

    clean(monkeypatch)

    out = capsys.readouterr().out
    assert not lane_dir.exists() and not (lane_root / run_id).exists()
    assert not charlie_lane.exists() and shared.is_dir()
    assert lane_root.is_dir()
    assert real_cache.is_dir() and (real_cache / "scratch.txt").is_file()
    assert f"Refused {lane_root}: recorded path is or contains the lane tmp root" in out
    assert (
        f"Refused {real_cache}: recorded path is, contains or lies inside the real uv cache" in out
    )
    assert f"Refused {shared}: recorded path contains another recorded temp area" in out


def test_clean_refuses_a_recorded_path_whose_ancestor_is_a_link(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#914 r1-1: a replaced <root>/<run_id> must not redirect removal elsewhere."""

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_link1111"
    unrelated = _make_dir(tmp_path / "unrelated")
    unrelated_bob = _make_dir(unrelated / "bob")
    lane_root = tmp_path / "lane-root"
    lane_root.mkdir()
    _make_directory_link(lane_root / run_id, unrelated)
    lane = lane_root / run_id / "bob"
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, lane=lane)

    clean(monkeypatch)

    out = capsys.readouterr().out
    assert unrelated.is_dir() and (unrelated_bob / "scratch.txt").is_file()
    assert _is_directory_link(lane_root / run_id)
    assert f"Refused {lane}: recorded path is redirected through {lane_root / run_id}" in out


def test_clean_does_not_remove_a_run_parent_without_eligible_children(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#914 r1-2: the empty-parent sweep must not bypass the run/liveness guards."""

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    active_run = "20261210_active1111"
    live_run = "20261210_live2222"
    lane_root = tmp_path / "lane-root"
    missing_lane = lane_root / active_run / "bob"
    missing_lane.parent.mkdir(parents=True)
    live_lane = _make_dir(lane_root / live_run / "bob")
    gone_lane = _make_dir(lane_root / live_run / "charlie")
    _write_manifest(manager.state_dir, active_run, manager.hub_id, status="active")
    _write_manifest(manager.state_dir, live_run, manager.hub_id)
    _record_area(manager.state_dir, "bob", active_run, manager.hub_id, lane=missing_lane)
    _record_area(manager.state_dir, "charlie", live_run, manager.hub_id, lane=gone_lane)
    _record_area(
        manager.state_dir,
        "bob",
        live_run,
        manager.hub_id,
        lane=live_lane,
        launcher_pid=os.getpid(),
        ended=False,
    )

    clean(monkeypatch)

    out = capsys.readouterr().out
    assert (lane_root / active_run).is_dir()
    assert lane_root.is_dir() and live_lane.is_dir() and not gone_lane.exists()
    assert f"Skipped {missing_lane}: run {active_run} is not finished (status active)" in out
    assert f"Skipped {live_lane}: its agent launcher is still running" in out
    assert f"Skipped {lane_root / live_run}: it still holds a recorded temp area" in out


def test_clean_refuses_an_ancestor_of_a_shared_cache(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#914 r1-3: a recorded parent of the uv/gh caches must not take them down."""

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_caches111"
    shared = tmp_path / "shared-caches"
    uv_cache = _make_dir(shared / "uv")
    xdg_cache = _make_dir(shared / "xdg")
    gh_cache = _make_dir(xdg_cache / "gh")
    monkeypatch.setenv("UV_CACHE_DIR", str(uv_cache))
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg_cache))
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, lane=shared)

    clean(monkeypatch)

    out = capsys.readouterr().out
    assert shared.is_dir() and (uv_cache / "scratch.txt").is_file()
    assert (gh_cache / "scratch.txt").is_file()
    assert f"Refused {shared}: recorded path is, contains or lies inside the real uv cache" in out


def test_clean_keeps_an_area_while_its_launcher_supervisor_runs(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#914 r1-4: the launcher, not the harness child, owns the area's lifetime."""

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_super1111"
    lane = _make_dir(tmp_path / "supervised-lane")
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(
        manager.state_dir,
        "bob",
        run_id,
        manager.hub_id,
        lane=lane,
        launcher_pid=os.getpid(),
        pid=child.pid,
        ended=True,
    )

    clean(monkeypatch)

    assert lane.is_dir()
    assert f"Skipped {lane}: its agent launcher is still running" in capsys.readouterr().out


def test_clean_refuses_a_stale_parent_that_holds_a_live_area(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#914 r1-4: same-agent records cannot recursively delete a live nested area."""

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_stale1111"
    stale = _make_dir(tmp_path / "stale")
    live = _make_dir(stale / "live")
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, lane=stale)
    _record_area(
        manager.state_dir,
        "bob",
        run_id,
        manager.hub_id,
        lane=live,
        launcher_pid=os.getpid(),
        ended=False,
    )

    clean(monkeypatch)

    out = capsys.readouterr().out
    assert stale.is_dir() and live.is_dir() and (live / "scratch.txt").is_file()
    assert f"Skipped {live}: its agent launcher is still running" in out
    assert f"Refused {stale}: recorded path contains {live}, which cannot be removed" in out


def test_clean_parent_sweep_refuses_a_redirected_run_directory(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#914 r1-1/r1-2: the parent sweep re-checks links before rmdir."""

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_redirect11"
    lane_root = tmp_path / "lane-root"
    lane = _make_dir(lane_root / run_id / "bob")
    unrelated = _make_dir(tmp_path / "unrelated-parent")
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, lane=lane)
    original = shutil.rmtree

    def replace_parent_after_removal(path: Path) -> None:
        original(path)
        if path == lane:
            parent = lane_root / run_id
            parent.rmdir()
            _make_directory_link(parent, unrelated)

    monkeypatch.setattr(shutil, "rmtree", replace_parent_after_removal)

    clean(monkeypatch)

    out = capsys.readouterr().out
    assert unrelated.is_dir() and (unrelated / "scratch.txt").is_file()
    assert (
        f"Refused {lane_root / run_id}: lane tmp run directory is redirected through "
        f"{lane_root / run_id}" in out
    )


def test_clean_refuses_host_and_effective_temp_roots_under_a_temp_override(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#914 r3-1: TMPDIR/TEMP/TMP must not hide the host's own temp root."""

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_tempoverride"
    configured = _make_dir(tmp_path / "configured-temp")
    host = _make_dir(tmp_path / "host-temp")
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(configured))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(configured))
    monkeypatch.setattr(cleanup, "platform_temp_roots", lambda: [host])
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, lane=configured)
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, lane=host)

    clean(monkeypatch)

    out = capsys.readouterr().out
    assert configured.is_dir() and (configured / "scratch.txt").is_file()
    assert host.is_dir() and (host / "scratch.txt").is_file()
    assert (
        f"Refused {configured}: recorded path is or contains a system temp root "
        f"({configured})" in out
    )
    assert f"Refused {host}: recorded path is or contains a system temp root ({host})" in out


def test_clean_ignores_temp_areas_recorded_for_another_hub(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_abcd0000"
    lane = _make_dir(tmp_path / "other-hub-lane")
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(manager.state_dir, "bob", run_id, "another-hub", lane=lane)

    clean(monkeypatch)

    assert lane.is_dir()
    assert "other-hub-lane" not in capsys.readouterr().out


def test_clean_keeps_a_run_parent_when_a_deeper_area_is_kept(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#914 r1-2: every blocked descendant, including a missing one, keeps the parent."""

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_deeper1111"
    lane_root = tmp_path / "lane-root"
    parent = lane_root / run_id
    direct_lane = _make_dir(parent / "bob")
    missing_cache = parent / "charlie" / "uv-cache"
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, lane=direct_lane)
    _record_area(
        manager.state_dir,
        "charlie",
        run_id,
        manager.hub_id,
        cache=missing_cache,
        launcher_pid=os.getpid(),
        ended=False,
    )

    clean(monkeypatch)

    out = capsys.readouterr().out
    assert not direct_lane.exists()
    assert parent.is_dir() and lane_root.is_dir()
    assert f"Skipped {missing_cache}: its agent launcher is still running" in out
    assert (
        f"Skipped {parent}: it still holds a recorded temp area that was kept "
        f"({missing_cache})" in out
    )


def test_clean_does_not_let_a_newer_pidless_exit_mask_an_older_live_harness(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#914 r1-4: an end row closes only the launch in whose window it appears."""

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    older_run = "20261210_older11111"
    newer_run = "20261210_newer11111"
    older_lane = _make_dir(tmp_path / "older-lane")
    newer_lane = _make_dir(tmp_path / "newer-lane")
    launcher = subprocess.Popen([sys.executable, "-c", "pass"])
    launcher.wait()
    newer_launcher = subprocess.Popen([sys.executable, "-c", "pass"])
    newer_launcher.wait()
    _write_manifest(manager.state_dir, older_run, manager.hub_id)
    _write_manifest(manager.state_dir, newer_run, manager.hub_id)
    _record_area(
        manager.state_dir,
        "bob",
        older_run,
        manager.hub_id,
        lane=older_lane,
        launcher_pid=launcher.pid,
        pid=os.getpid(),
        ended=False,
    )
    _record_area(
        manager.state_dir,
        "bob",
        newer_run,
        manager.hub_id,
        lane=newer_lane,
        launcher_pid=newer_launcher.pid,
        pid=launcher.pid,
        ended=False,
    )
    with (manager.state_dir / "sessions" / "bob.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                {"event": "exit", "agent": "bob", "hub_id": manager.hub_id, "run_id": newer_run}
            )
            + "\n"
        )

    clean(monkeypatch)

    out = capsys.readouterr().out
    assert older_lane.is_dir() and (older_lane / "scratch.txt").is_file()
    assert not newer_lane.exists()
    assert f"Skipped {older_lane}: its agent launcher is still running" in out


def test_clean_keeps_a_recorded_cache_inside_a_live_lane(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#914 r1-4: an area inside a live one is protected before any deletion."""

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    run_id = "20261210_inside1111"
    lane = _make_dir(tmp_path / "live-lane")
    cache = _make_dir(lane / "uv-cache")
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(
        manager.state_dir,
        "bob",
        run_id,
        manager.hub_id,
        lane=lane,
        launcher_pid=os.getpid(),
        ended=False,
    )
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, cache=cache)

    clean(monkeypatch)

    out = capsys.readouterr().out
    assert lane.is_dir() and cache.is_dir() and (cache / "scratch.txt").is_file()
    assert f"Skipped {lane}: its agent launcher is still running" in out
    assert (
        f"Refused {cache}: recorded path is inside {lane}, which cannot be removed "
        f"(its agent launcher is still running)" in out
    )


def test_clean_refuses_a_lane_that_is_a_registered_worktree(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#914 r2-1: the selected hub's worktree stays under the worktree guards."""

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    worktree, _ = manager.ensure("bob")
    keep = worktree / "work.txt"
    keep.write_text("keep\n", encoding="utf-8")
    run_id = "20261210_worktree111"
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, lane=worktree)

    with pytest.raises(SystemExit) as exc:
        clean(monkeypatch, "--safe")

    assert exc.value.code == 1
    assert worktree.is_dir() and keep.is_file()
    assert (
        f"Refused {worktree}: recorded path is, contains or lies inside the registered "
        f"worktree {worktree}" in capsys.readouterr().out
    )


def test_clean_refuses_another_hubs_worktree_recorded_as_a_lane(
    cleanup_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#914 r2-1: a lane record cannot bypass the cross-hub worktree guard."""

    manager, _, _ = make_manager(cleanup_repo, tmp_path)
    other, _, _ = make_manager(cleanup_repo, tmp_path, hub="other")
    other_worktree, _ = other.ensure("bob")
    keep = other_worktree / "keep.txt"
    keep.write_text("keep\n", encoding="utf-8")
    run_id = "20261210_worktree222"
    _write_manifest(manager.state_dir, run_id, manager.hub_id)
    _record_area(manager.state_dir, "bob", run_id, manager.hub_id, lane=other_worktree)

    clean(monkeypatch)

    assert other_worktree.is_dir() and keep.is_file()
    assert (
        f"Refused {other_worktree}: recorded path is, contains or lies inside the "
        f"registered worktree {other_worktree}" in capsys.readouterr().out
    )


@pytest.mark.parametrize("safe", [False, True])
def test_clean_sweeps_dead_doctor_storage(
    cleanup_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, safe: bool
) -> None:
    root = (tmp_path / "login storage").resolve()
    root.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert root in doctor_cleanup.cleanup_roots()
    data = root / "robomate-doctor-dead"
    doctor_cleanup.create_pending(data, "provider")
    (data / "opencode.db").write_bytes(b"synthetic")
    monkeypatch.setattr(doctor_cleanup, "process_alive", lambda _: False)
    clean(monkeypatch, *(["--safe"] if safe else []))
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("case", ["live", "mismatch", "nested", "foreign", "symlink"])
def test_doctor_sweep_preserves_live_or_untrusted_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    root = tmp_path.resolve()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    named = root / "robomate-doctor-test"
    marker = doctor_cleanup.marker_path(named)
    target = named
    if case == "mismatch":
        target = root / "robomate-doctor-other"
    elif case == "nested":
        target = root / "subdir" / named.name
    elif case == "symlink":
        target = root / "outside" / named.name
    # #1104: build the marker through the production path so it carries the
    # explicit access `create_pending` produces. A marker written directly
    # into pytest's 0o700 temp directory instead inherits OWNER RIGHTS
    # inherit-only access on Windows; once the owner is set, a non-elevated
    # user can no longer read it and the sweep reports Permission denied
    # rather than the diagnostic under test. `create_pending`'s private
    # directory grants the user explicit FullControl on Windows (0o700
    # itself on POSIX), which the marker inherits and keeps.
    doctor_cleanup.create_pending(named, None)
    if case == "symlink":
        # Keep the production marker (and its access) but make the directory
        # it names a link, which the sweep must refuse to follow. Removing
        # `named` cannot remove the marker: it is the marker's sibling.
        shutil.rmtree(named)
        target.mkdir(parents=True)
        _make_directory_link(named, target)
    else:
        if case in ("mismatch", "nested"):
            # Rewrite the marker in place (same file, same access) so its
            # recorded path disagrees with the derived target.
            marker.write_text(
                json.dumps({"ephemeral_dir": str(target), "pid": os.getpid()}),
                encoding="utf-8",
            )
        if target != named:
            target.mkdir(parents=True)
    evidence = target / "keep"
    evidence.touch()
    if case != "live":
        monkeypatch.setattr(doctor_cleanup, "process_alive", lambda _: False)
    if case == "foreign":
        if sys.platform == "win32":
            monkeypatch.setattr(doctor_cleanup, "_windows_security", lambda path, _: path != target)
        else:
            # The marker is ours, while the target has a different uid.
            uid = os.getuid()
            owners = iter((uid, uid + 1))
            monkeypatch.setattr(os, "getuid", lambda: next(owners, uid))
    remove_attempts: list[Path] = []
    monkeypatch.setattr(doctor_cleanup, "remove_pending", remove_attempts.append)
    doctor_cleanup.sweep_pending()
    assert remove_attempts == []
    assert marker.is_file()
    assert evidence.is_file()
    diagnostic = capsys.readouterr().err
    if case == "live":
        assert diagnostic == ""
    elif case == "foreign":
        assert "marker target is owned by another user" in diagnostic
    elif case == "symlink":
        assert "marker target is not a regular directory" in diagnostic
    else:
        assert "marker target does not match its expected direct child" in diagnostic


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows ACLs")
def test_doctor_private_storage_has_only_the_current_users_acl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PowerShell 7 contributes its own module directories to this variable.
    monkeypatch.setenv("PSModulePath", str(tmp_path / "PowerShell/7/Modules"))
    data = tmp_path / "robomate-doctor-private"
    doctor_cleanup.create_pending(data, None)
    # Independently read both ACLs from Windows while the marker exists.
    executable = (
        Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
        / "System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    script = """
$ErrorActionPreference = 'Stop'
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
foreach ($path in @($env:TEST_DOCTOR_DATA, ($env:TEST_DOCTOR_DATA + '.cleanup.json'))) {
    $acl = Get-Acl -LiteralPath $path
    if ($acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -ne $user) {
        throw "Windows owner SID differs for $path"
    }
    $rules = $acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier])
    if ($rules.Count -ne 1 -or $rules[0].IdentityReference.Value -ne $user -or
        $rules[0].AccessControlType -ne 'Allow') {
        exit 1
    }
}
"""
    result = subprocess.run(
        [str(executable), "-NoProfile", "-NonInteractive", "-Command", script],
        env={
            **{key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"},
            "TEST_DOCTOR_DATA": str(data),
        },
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=30,
    )
    try:
        assert result.returncode == 0, result.stderr
        doctor_cleanup.write_pending(data, "provider", ["cred_synthetic"])
        assert doctor_cleanup._windows_security(doctor_cleanup.marker_path(data), "owner")
    finally:
        doctor_cleanup.remove_pending(data)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux runtime directory")
def test_doctor_prefers_private_linux_runtime_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = tmp_path / "runtime"
    fallback = tmp_path / "fallback"
    runtime.mkdir(mode=0o700)
    fallback.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(tempfile, "tempdir", str(fallback))
    run = tmp_path / "run"
    assert doctor_cleanup.private_data_path(run, "test").parent == runtime.resolve()
    runtime.chmod(0o755)
    assert doctor_cleanup.private_data_path(run, "test").parent == fallback.resolve()


def test_doctor_keeps_pending_marker_when_removal_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "robomate-doctor-blocked"
    doctor_cleanup.create_pending(data, "provider")
    marker = doctor_cleanup.marker_path(data)

    def denied(path: Path) -> None:
        raise PermissionError(path)

    with monkeypatch.context() as blocked:
        blocked.setattr(shutil, "rmtree", denied)
        with pytest.raises(PermissionError):
            doctor_cleanup.remove_pending(data)
        assert data.is_dir()
        assert marker.is_file()
    doctor_cleanup.remove_pending(data)
    assert not data.exists()
    assert not marker.exists()


@pytest.mark.parametrize("action", ["create", "owner"])
def test_doctor_windows_acl_subprocess_drops_newer_powershell_module_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setenv("PSModulePath", str(tmp_path / "PowerShell/7/Modules"))
    observed: list[dict[str, str]] = []

    def run(
        argv: list[str], *, env: dict[str, str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        observed.append(env)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    path = tmp_path / "login"
    assert doctor_cleanup._windows_security(path, action)
    assert len(observed) == 1
    assert "PSMODULEPATH" not in {key.upper() for key in observed[0]}
    assert observed[0]["ROBOMATE_DOCTOR_PRIVATE_PATH"] == str(path)
    assert observed[0]["ROBOMATE_DOCTOR_PRIVATE_ACTION"] == action


def test_doctor_windows_acl_failure_includes_the_process_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["stderr"] == subprocess.PIPE
        return subprocess.CompletedProcess(argv, 1, "", "Synthetic ACL failure")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(OSError, match="exited 1: Synthetic ACL failure"):
        doctor_cleanup._windows_security(tmp_path, "create")


@pytest.mark.parametrize("initial", [True, False])
def test_doctor_windows_marker_checks_its_owner_before_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: bool
) -> None:
    data = tmp_path / "robomate-doctor-check-marker"
    data.mkdir()
    marker = doctor_cleanup.marker_path(data)
    if not initial:
        marker.write_text("existing metadata", encoding="utf-8")

    calls: list[tuple[Path, str]] = []

    def reject_owner(path: Path, action: str) -> bool:
        calls.append((path.parent, action))
        return False

    monkeypatch.setattr(doctor_cleanup, "_windows_security", reject_owner)
    with monkeypatch.context() as windows:
        windows.setattr(sys, "platform", "win32")
        with pytest.raises(OSError, match="could not set the OpenCode cleanup marker owner"):
            doctor_cleanup.write_pending(data, None, [], initial=initial)

    assert calls == [(data, "marker")]
    assert list(data.iterdir()) == []
    if initial:
        assert not marker.exists()
    else:
        assert marker.read_text(encoding="utf-8") == "existing metadata"
