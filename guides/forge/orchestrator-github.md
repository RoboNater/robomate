# GitHub Orchestrator Appendix

Write every Markdown body (PR description, comment, issue body) to a uniquely
named file in the agent's own temporary directory — never a shared `/tmp` path
(#3's incident uploaded a stale file from an earlier run) — and pass
that file with `--body-file`. Never pass Markdown inline. This applies on both
POSIX shells and PowerShell.

Read issues, including their full discussion, with
`gh issue view <number> --repo <owner>/<repository> --json title,body,comments`.
When its output is piped or redirected, `--comments` alone prints only the
comments; the `--json` form returns the body and every comment together.
Read a change request and its discussion with `gh pr view <pr_url> --comments`
and its diff with `gh pr diff <pr_url>`.
For resume and result verification, read the full current head, state, base
and merge commit:

```sh
gh pr view <pr_url> --json headRefOid,headRefName,state,baseRefName,mergeCommit
```

Before a report states whether the change request is open or merged, or what
its checks show, read it again with
`gh pr view <pr_url> --json state,mergedAt,statusCheckRollup` and give the time
of the read. The same live-verification rule covers every other forge-state
claim her report makes: before stating whether a remote branch exists, read
it with the recommended matching-refs read
`gh api repos/<owner>/<repo>/git/matching-refs/heads/<branch> --method GET`
(the branch-existence read below); before stating whether a follow-up issue has
been filed, its state, or its URL, read it with
`gh issue view <number> --json state,url,title`. Verify at write time, never
infer from a remembered guide rule or an earlier read, and record the read
and the time of the read where the claim is made; a claim that cannot be
verified live is reported unverified, not as fact. Before a report restates the
change request's description (for example a stale Validation line or summary),
re-read it with `gh pr view <pr_url> --json body` and give the time of the read.

When the final merge gate invariant holds, checkpoint the event/action and run:

```text
gh pr merge <pr_url> --<merge_method> --match-head-commit <approved head>
```

Read the PR back with `check_merge_gate(pr_url, expected_head_sha=<approved head>)`.
Require `pr_state == merged`, `head_matches` and a non-null `merged_sha` before
WRAP-UP; that gate reading is what records the forge's target commit in the hub.
A `--match-head-commit` refusal routes to the gate or RE-REVIEW. Use the gate's
`pr_state` to determine whether the merge happened, including when the CLI exits
nonzero after a successful server-side merge. When the gate cannot answer, fall
back to `gh pr view`: confirm `state == "MERGED"`, the recorded head equals the
approved head, and read `mergeCommit.oid`, logging that this fallback does not
record `merged_sha` in the hub. Use `gh pr view` for the `headRefName` branch-name
lookup below too; it never substitutes for the gate reading. Once the merged state
and approved head are verified, delete only the remote branch named by
`headRefName`, through `gh` rather than a git transport:

```sh
gh pr view <pr_url> --json headRefName -q .headRefName
gh api -X DELETE repos/{owner}/{repo}/git/refs/heads/<branch>
```

Never use `gh pr merge --delete-branch` in a linked worktree: it can try to
remove another agent’s worktree. Never delete the local branch or its worktree
during merge; operator-only
`robomate clean` owns that cleanup. Verify the exact ref through `gh`, whatever
the delete call reported:

```sh
gh api repos/<owner>/<repo>/git/matching-refs/heads/<branch> --method GET
```

Do not discard stderr when relying on an exit code (for example
`>/dev/null 2>&1`): an exit code alone cannot tell a 404 from an auth or
network failure. Report exactly one of three outcomes: present, absent only
on confirmed absence, or unverified when the lookup fails; a failed lookup is
unverified, never absent or deleted. A successful response naming the exact
`refs/heads/<branch>` ref means the branch is present; report an outstanding
cleanup item. Absence is confirmed only by a successful matching-refs
response without that exact ref, or by the branch-specific 404
(`"message": "Branch not found"`) on the branches read
(`gh api repos/<owner>/<repo>/branches/<branch>`) after a same-credentials
known-good read succeeds for a branch known to exist (the default branch):
GitHub also returns 404 for an existing private repository when the
credentials lack access, so a 404 alone does not prove absence; on confirmed
absence count the branch as already deleted (for example, GitHub may have
deleted it automatically). Any other result means the lookup failed: report
cleanup as unverified. Keep the verified merge result in every case; do not
retry the merge merely to delete a branch.
Log the reviewed SHA, any rebase head, and merged SHA as full 40-character SHAs, plus the review-comment URL and every check name/bucket. Never merge from a stale or unreadable gate.

After the merged read-back succeeds and before WRAP-UP, post the merge-record
comment the MERGE section requires:

```text
gh pr comment <pr_url> --body-file <file>
```

Start it as `Orchestrator agent <name> on behalf of <account>` and say it is the
orchestrator's merge record. Include the reviewed head (full SHA) with the
review-comment URL of the final approving review (the last approving
`ReviewerResult` before merge; a clean rebase adds no review), and the approved
head when it differs because a clean rebase retained approval at the rebased
head. Include any CI failure on a reviewed or approved head along the path, its
diagnosis and repair or re-run, any rebase's head before -> after and base
before and after and new head with `conflict_files` empty or the focused
re-review URL, any operator decision that changed the path with its recorded
`question_id` and a neutral summary, the final check names and results, and the
merged SHA. One or two lines with the approved head, review URL and merged SHA
suffice when the path was simple. For `deliver: pr`, post the same record at
WRAP-UP with no merged SHA and say the PR remains unmerged by policy.

For counter-only reservations close-out, verify the update with
`gh issue view <number> --repo <owner>/<repository>`.
