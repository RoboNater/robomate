# GitHub Forge Appendix

GitHub-specific CLI commands using the `gh` tool. The role guide above says
what to do; this appendix says how to do it on GitHub.

Write every Markdown body (PR description, review comment, issue body) to a
uniquely named file in the agent's own temporary directory — never a shared
`/tmp` path (#3's roadmap incident uploaded a stale file from an earlier run) —
and pass that file with `--body-file`. Never pass Markdown inline. This applies
on both POSIX shells and PowerShell.

Make every forge write with the `gh` CLI — `gh pr create`, `gh pr comment` and
`gh issue create` — not with a harness's built-in GitHub connector (for example
`codex_apps/github.*`). That connector drew the automatic approval-review
refusal and posts under a different identity (a GitHub App), not the worker's
`gh` account. Write each Markdown body with `--body-file` as above.

## Change requests (pull requests)

- **Read an issue** (implementer, reviewer), including its full discussion:
  ```sh
  gh issue view <issue-number-or-url> --json title,body,comments
  ```
  `gh issue view --comments` prints only the comments when its output is piped
  or redirected. The `--json` form above returns the body and every comment
  together; confirm both came back before relying on the read.
- **Read a change request** (reviewer):
  ```sh
  gh pr view <number-or-url> --comments
  gh pr diff <number>
  ```
  `view` shows the title, body, and discussion; `diff` shows the raw diff.
- **Read a change request's current state** (closeout report):
  ```sh
  gh pr view <number> --json state,mergedAt,statusCheckRollup
  ```
  Use this read before a report states whether the change request is open or
  merged, or what its checks show, and give the time of the read. The same
  live-verification rule covers every other forge-state claim a closeout
  report or disposition makes: before stating whether a remote branch exists,
  use the branch-existence read below; before stating whether a follow-up
  issue has been filed, its state, or its URL, use the issue-state read below.
  Verify at write time, never infer from a remembered guide rule, and record
  the read and the time of the read where the claim is made.
- **Read a change request's description** (closeout report):
  ```sh
  gh pr view <number> --json body
  ```
  Use this read before a report restates the description (for example a stale
  Validation line or summary), and give the time of the read.
- **Create pull request** (implementer):
  ```sh
  gh pr create --head <branch> --base <base_branch> --title "..." --body-file <file>
  ```
- **Verify PR head SHA** (implementer, reviewer, rebase):
  ```sh
  gh pr view <number-or-url> --json headRefOid -q .headRefOid
  ```
  Always read the current head SHA back from GitHub before submitting results.
  Name the change request explicitly: without an argument `gh` reads the
  current branch, which fails on a detached checkout. That read can lag a push
  by a few seconds: if it does not match the SHA you pushed, re-read it before
  reporting.
- **Fetch a change-request head inside a sandbox** (reviewer, implementer):
  a sandbox can hide the host's SSH keys, so fetch over HTTPS, which needs
  no SSH key:
  ```sh
  git fetch https://github.com/<owner>/<repo>.git refs/pull/<number>/head
  ```
  For a private repository whose plain HTTPS fetch asks for credentials, use
  the `gh` credential helper form instead:
  ```sh
  git -c credential.helper='!gh auth git-credential' fetch https://github.com/<owner>/<repo>.git refs/pull/<number>/head
  ```
  Then `git switch --detach FETCH_HEAD` and confirm
  `git rev-parse HEAD` equals the assigned head SHA (the **Verify PR head
  SHA** read above) before relying on the checkout. Never retry the SSH
  fetch unsandboxed; the bypass is forbidden (#936).
- **Fetch the default branch inside a sandbox** (implementer, reviewer,
  orchestrator): initial pickup has no change-request ref to fetch, so when
  SSH keys are hidden fetch the default branch over HTTPS instead (use the
  `gh` credential-helper form above for a private repository):
  ```sh
  git fetch https://github.com/<owner>/<repo>.git <default-branch>
  ```
  `FETCH_HEAD` is then the refreshed starting ref: confirm it equals the
  `.commit.sha` from
  `gh api repos/<owner>/<repo>/branches/<default-branch>`, then branch from
  it (`git switch --no-track -c <branch> FETCH_HEAD`) or switch detached to it.
- **Check whether a remote branch exists**:
  ```sh
  gh api repos/<owner>/<repo>/git/matching-refs/heads/<branch> --method GET
  ```
  Use that read. Do not discard stderr when relying on an exit code.
  Use it before stating whether a remote branch exists; record the read,
  what it showed, and the time of the read.
  Report exactly one of three outcomes: present, absent only on confirmed
  absence, or unverified when the lookup fails; a failed lookup is
  unverified, never absent or deleted. Present: a success naming the exact
  `refs/heads/<branch>` ref. Absent: a successful matching-refs response
  without that exact ref, or the branch-specific 404
  (`"message": "Branch not found"`) on
  `gh api repos/<owner>/<repo>/branches/<branch>` after a same-credentials
  known-good read succeeds (the default branch). A 404 alone proves
  nothing: it can mean the credentials lack access. Any other result is
  unverified, not absent.

## Follow-up issues

- **Read an issue's current state** (closeout report):
  ```sh
  gh issue view <number> --json state,url,title
  ```
  Use this issue read before a closeout report or disposition states whether
  a follow-up issue has been filed or is still open, what state it is in, or
  its URL; record the read, what it showed, and the time of the read where the
  claim is made. A claim that a follow-up issue has not been filed is a
  forge-state claim too: verify it with this read rather than inferring it
  from an earlier pass that had not filed it yet.
- **Create a follow-up issue** (implementer, reviewer; FOLLOW-UP tasks):
  ```sh
  gh issue create --title "..." --body-file <file>
  ```
  Write the issue body with `--body-file` as for a PR description above, and
  use the `gh` CLI rather than a built-in connector.

## Discussions and reviews

- **Post review comment** (reviewer):
  ```sh
  gh pr comment <pr_url> --body-file <file>
  ```
  Write the comment body (starting with `Reviewer agent <name> on behalf of
  <account>...`) to the file first. Retain the returned comment URL and report
  it as `review_url`.
