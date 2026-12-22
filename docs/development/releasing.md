# Releasing robomate

PRs merge to `main`, the default branch for issue closing and robomate runs.
Users install tagged releases. There is no long-lived `dev` branch to keep in
sync. The first release was `v0.2.0`, and `v0.3.0` was the first with a
published Windows wizard. The owner decides when to ship 1.0.0, at or after
the MVP.

All workspace packages share one `X.Y.Z` version. Before 1.0, a minor release
(for example, 0.2.0 to 0.3.0) can add features or break compatibility. Reserve
patch releases for bug fixes. Treat a change as breaking if existing use stops
working or a user must act. Check CLI commands and options, configuration
keys, hub database migrations and hub/worker compatibility. The database and
`hub.schema_version` counters remain independent of the package version and
of each other. Reserve changes to them separately in
[#409](https://github.com/RoboNater/robomate/issues/409).

## Prepare

1. Review changes since the previous release. Draft notes covering fixes,
   features, known issues, breaking changes, backup and upgrade instructions.
   Tell users to stop hubs and agents before upgrading. On Windows the
   installer refuses while robomate programs are running and lists them.
2. In a PR, set `project.version` in the root and every workspace member's
   `pyproject.toml` to the intended final version. Run `uv lock`, then
   `uv run --locked python dev/dependency-licenses.py --update`. Review the
   lock and [license evidence](../dependency-licenses.md) and commit them.
   The lock should change only the workspace packages' versions. Expect a
   large diff in `docs/dependency-license-facts.json`, because thousands of
   dependency-graph paths embed the workspace version. Check that each changed
   line only substitutes the version or the lock hash
   ([#1028](https://github.com/RoboNater/robomate/issues/1028) tracks
   collapsing this diff). Run `uv run --locked python dev/validate.py` and check
   `uv run --locked robomate --version`. Merge through review and required CI.
3. The [install command](../user-guide.md#install-robomate-as-a-tool) downloads
   the script from `main`. Keep it compatible with older releases. Verify
   installation of the previous tag with that script when one exists.

## Test a candidate

The owner tags the tested merge commit as `vX.Y.Z-rc.N`, starting at `rc.1`,
for example `v0.3.0-rc.1` for version 0.3.0. With `SHA` set to the
reviewed commit, run `git tag -a v0.3.0-rc.1 "$SHA" -m "0.3.0 candidate 1"`
and `git push origin refs/tags/v0.3.0-rc.1`.

**Tag Release** builds the Windows wizard from the new candidate tag's commit
and creates a GitHub pre-release with `robomate-setup-0.3.0-rc.1.exe` attached.
It leaves an existing release alone. GitHub suppresses workflow runs for
release events from the workflow's own `GITHUB_TOKEN`, so Publish Installer
doesn't build the wizard again.

On Linux and native Windows, append `--ref v0.3.0-rc.1` to the install
command. Test a clean install and an upgrade from the previous release.
Check the printed ref,
`robomate --version` and the full commit. Complete an ordinary robomate run
on the candidate.

On Windows, also download the candidate wizard from the pre-release and test
a clean install and an upgrade with it. Check `robomate --version` in a new
terminal after each and verify the full commit. Compare the downloaded
wizard's SHA-256 (`Get-FileHash -Algorithm SHA256 <installer.exe>`) with
the hash in the Tag Release build log. Record the run URL, resolved commit
and both hashes in the candidate evidence, for example a record under
`docs/evidence/` like [the 0.3.0 one](../evidence/i993-release-candidate-20261217.md).

If a fix is needed, merge it and test a new candidate with the next N.
**Never move or reuse a published tag.**

## Tag and announce

The owner tags the exact passing candidate commit without a version bump.
For example, run `git tag -a v0.3.0 'v0.3.0-rc.1^{commit}' -m "0.3.0"`
and `git push origin refs/tags/v0.3.0`. Candidates and finals both report
`X.Y.Z`. Use the commit to identify the build and the installer's ref to
distinguish tags on that same commit.

Tag Release ignores final tags. The owner publishes the GitHub release from
the existing final tag with the notes and upgrade steps, for example
`gh release create v0.3.0 --verify-tag --title v0.3.0 --notes-file notes.md`.
`--verify-tag` stops `gh` from creating a tag if the push failed. Check that
the release is marked Latest. **Publish Installer** builds and attaches
`robomate-setup-0.3.0.exe` from the same commit. Download it, compare its
SHA-256 with the Publish Installer build log, and record the final wizard's
SHA-256 with the run URL and commit in the release evidence. Keep both the
candidate and final wizard hashes, since they are separate builds with
different version labels.

Run the documented command without `--ref` in a clean tool directory and
verify it selects the highest final version and its commit.

## Release work in robomate runs

A hub run delivers one PR. After that PR merges, the hub refuses further
implementer tasks and only allows close-out. Plan each PR in its own run, or
as a direct PR:

1. The version bump from Prepare.
2. The candidate evidence, after the owner pushes the `rc.N` tag and Tag
   Release succeeds. That PR can close the release issue.

Agents never push tags or create releases. A workfile should not plan a tag
or release during a run. The owner tags candidates between runs and
publishes the final release after the evidence PR merges.

## Patch an older line

Fix and review the bug on `main` first. Create a short-lived `release/X.Y`
branch from that line's latest final tag, for example
`git switch -c release/0.2 v0.2.0`. Cherry-pick the merged fix with
`git cherry-pick -x <fix-sha>` on a topic branch based on it and target the
maintenance branch for review. Prepare, test and publish the next patch there
using the same procedure. On a line that predates the publishing workflows,
such as `v0.2.x`, the owner publishes releases manually and they have no wizard.
Retire the maintenance branch after release. If a higher minor exists,
verify the patch with an explicit `--ref` and confirm the default still picks
the higher line.
