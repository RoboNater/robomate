# GitLab Forge Appendix

GitLab-specific CLI commands using the `glab` tool (minimum version 1.36.0;
1.135.0, current stable on 2026-12-07, tested) and the REST API through
`glab api`. The role guide above says what to do; this appendix says how to do
it on GitLab.

`<host>` is the GitLab host from the hub's origin project, `<project>` is that
project's path (for example, `RoboNater/robomate-glab-sandbox`), and
`<group%2Fproject>` is its URL-encoded form
(`RoboNater%2Frobomate-glab-sandbox`). Pass `--hostname <host>` on every
`glab api` call, and `-R <host>/<project>` wherever a `glab` subcommand
selects the repository.

`glab api` reports a missing object differently by version: 1.36.0 exits 0,
while 1.131.0 and later exit 1, and all print the same `{"message":"404 …"}`
body. Where a read's exit status decides whether something exists, check the
response body too before treating the read as a success or as absent.

Write every Markdown body (MR description, review note, issue body) to a
uniquely named file in the agent's own temporary directory — never a shared
`/tmp` path (#3's roadmap incident uploaded a stale file from an earlier run) —
and pass that file with `-F <field>=@<file>` (for example `-F
description=@<file>`). Never pass Markdown inline. This applies on
both POSIX shells and PowerShell.

## Change requests (merge requests)

- **Read an issue** (implementer, reviewer), including its full discussion:
  ```sh
  glab issue view <issue-number-or-url> -R <host>/<project> --comments --per-page 100
  ```
  On the minimum 1.36.0, `--comments` returns one page of notes (20 by
  default). From 1.131.0 it returns every note, and `--page N` returns page N
  to the end. The `--per-page 100` loop still reads every note on both: read
  further pages with `--page 2`, `--page 3`, ... until a page comes back
  short, so a note beyond the first page is not missed. Confirm the body and
  every note came back before relying on the read.
- **Read a change request** (reviewer):
  ```sh
  glab mr view <iid> -R <host>/<project> --comments
  glab mr diff <iid> -R <host>/<project>
  ```
  `view` shows the title, body, and discussion; `diff` shows the raw diff.
- **Read a change request's current state** (closeout report):
  ```sh
  glab api projects/<group%2Fproject>/merge_requests/<iid> --hostname <host>
  ```
  Read `.state`, `.merged_at`, `.sha` and the head pipeline status. Use this
  read before a report states whether the change request is open or merged, or
  what its checks show, and give the time of the read. The same
  live-verification rule covers every other forge-state claim a closeout
  report or disposition makes: before stating whether a remote branch exists,
  use the branch-existence read below; before stating whether a follow-up
  issue has been filed, its state, or its URL, use the issue-state read below.
  Verify at write time, never infer from a remembered guide rule, and record
  the read and the time of the read where the claim is made.
- **Create merge request** (implementer; `glab mr create --help` on the
  minimum 1.36.0 has no description-from-file flag, which was added in
  1.131.0, so create through the REST API with the same `@file` form the
  review-note recipe uses; `-f` is the raw-string form, so a numeric or
  `@`-leading title is not retyped):
  ```sh
  glab api --hostname <host> --method POST projects/<group%2Fproject>/merge_requests -f source_branch=<branch> -f target_branch=<base_branch> -f title=<title> -F description=@<file>
  ```
  Read `.iid` and `.web_url` from the response.
- **Verify MR head SHA** (implementer, reviewer, rebase):
  `glab mr view -F json` exists from 1.131.0 and prints `merge_commit_sha` and
  `squash_commit_sha`, but the 1.36.0 minimum rejects the flag, so read the
  head SHA through the REST API, which works on both versions:
  ```sh
  glab api projects/<group%2Fproject>/merge_requests/<iid> --hostname <host>
  ```
  Read the top-level `.sha` property from the returned JSON. Always verify the
  SHA from GitLab before submitting results. That read can lag a push by a few
  seconds, like the GitHub read: if it does not match the SHA you pushed,
  re-read it before reporting.
- **Fetch a merge-request head inside a sandbox** (reviewer, implementer):
  a sandbox can hide the host's SSH keys, so fetch the source branch over
  HTTPS, which needs no SSH key:
  ```sh
  git fetch https://<host>/<project>.git <source_branch>
  ```
  Then `git switch --detach FETCH_HEAD` and confirm `git rev-parse HEAD`
  equals the `.sha` from the **Verify MR head SHA** read above before
  relying on the checkout. Never retry the SSH fetch unsandboxed; the
  bypass is forbidden (#936).
- **Fetch the default branch inside a sandbox** (implementer, reviewer,
  orchestrator): initial pickup has no merge-request ref to fetch, so when
  SSH keys are hidden fetch the default branch over HTTPS instead:
  ```sh
  git fetch https://<host>/<project>.git <default-branch>
  ```
  `FETCH_HEAD` is then the refreshed starting ref: confirm it equals the
  `.commit.id` of the access-confirmed branch read below for
  `<default-branch>`, then branch from it
  (`git switch --no-track -c <branch> FETCH_HEAD`) or switch detached to it.
- **Check whether a remote branch exists**:
  ```sh
  glab api --hostname <host> projects/<group%2Fproject>/repository/branches/<branch with / encoded as %2F> --method GET
  ```
  Recommend that read (the GitLab equivalent of GitHub's matching-refs
  check). Do not discard stderr when relying on an exit code (for example
  `>/dev/null 2>&1`): an exit code alone cannot tell a 404 from an auth or
  network failure.
  Use this branch-existence read before a closeout report or disposition
  states whether a remote branch exists; record the read, what it showed, and
  the time of the read where the claim is made.
  URL-encode `/` as `%2F` in the branch parameter too: robomate's generated
  branch names contain slashes, so branch `feature/example-branch` is read
  as `projects/<group%2Fproject>/repository/branches/feature%2Fexample-branch`.
  Report exactly one of three outcomes: present, absent only on confirmed
  absence, or unverified when the lookup fails; a failed lookup is
  unverified, never absent or deleted. A response naming that branch means
  it is present. A 404-like result does not by itself prove absence (it can
  reflect missing access): first make a same-credentials known-good read
  (the same branch read for a branch known to exist, the default branch).
  Only when that known-good read succeeds and this read reports the branch
  not found is the branch absent (confirmed absence). Remember the version caveat
  above: a 404 may appear in the response body even when `glab api` exits
  0, so check the body before treating the read as a success or as absent.
  Any other result is unverified, not absent.

## Follow-up issues

- **Read an issue's current state** (closeout report):
  ```sh
  glab api --hostname <host> projects/<group%2Fproject>/issues/<iid>
  ```
  Read `.state` and `.web_url` from the response (checking the response body
  as well as the exit status, per the version caveat above). Use this issue
  read before a closeout report or disposition states whether a follow-up
  issue has been filed or is still open, what state it is in, or its URL;
  record the read, what it showed, and the time of the read where the claim is
  made. A claim that a follow-up issue has not been filed is a forge-state
  claim too: verify it with this read rather than inferring it from an earlier
  pass that had not filed it yet.

## Discussions and reviews

- **Post review note** (reviewer) through the Notes REST API, which is part of
  GitLab's stable REST API and does not change with `glab`'s subcommand layout.
  The guides post notes this way on purpose: from 1.131.0 `glab mr note` is a
  command group with experimental subcommands.
  ```sh
  glab api --hostname <host> --method POST projects/<group%2Fproject>/merge_requests/<iid>/notes -F body=@<file>
  ```
  A note response carries an `id` but no `web_url`. Take the `id` from the
  response and build `ReviewerResult.review_url` as `<MR URL>#note_<id>`. Read
  the note back by that `id` before reporting it:
  ```sh
  glab api --hostname <host> projects/<group%2Fproject>/merge_requests/<iid>/notes/<id>
  ```
  confirming `resolvable: false`. Top-level notes are non-resolvable and can
  never become a `discussions_not_resolved` merge blocker. Do not create
  resolvable discussion threads for review comments.
