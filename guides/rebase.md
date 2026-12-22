# Rebase

You have been assigned a `rebase` task. A reviewer approved a change request at
a specific commit, but the change request's base branch has moved on since
then, or the change request now conflicts with it. Your job is to bring the
change request up to date **without changing what was approved**, and to report
exactly what you had to change to do it.

The assignment gives you the change-request URL and `pr_head_sha`, the approved
head.

## What happens with your report

Your `conflict_files` list decides what happens next (spec §5 REBASE):

- **Empty** — Alice merges your new head without another review.
- **Not empty** — the new head goes back to the reviewer, who reads the files
  you list.

So an empty list is a claim, not a default. It says that git combined every
file on its own and that you changed nothing else. The claim is checkable:
`git range-diff` between the approved commits and your rebased ones has to show
the approved changes unchanged. If you are unsure whether a file counts, list it.

## Procedure

1. **Start from the approved head.** Check out the change-request branch and
   confirm that `git rev-parse HEAD` equals `pr_head_sha`. If it does not,
   someone else has pushed since the approval. Stop and submit
   `outcome: blocked`, and say so in the blocker. Do not rebase a head nobody
   approved. Call `get_role_guide(role)` for this assignment as the worker
   protocol requires; an `unchanged (<sha256>)` reply satisfies that fresh
   check, and `force=True` returns the full guide when the earlier copy is no
   longer in your context (for example after compaction).
2. **Bring in the base.** Fetch the base branch (usually `main`) and either
   merge it into the change-request branch (`git merge origin/main`) or rebase
   onto it. A merge keeps the approved commits intact and needs no force-push,
   so prefer it. If you do rebase, push with
   `git push --force-with-lease=<branch>:<pr_head_sha> origin <branch>` so that
   a push you have not seen makes yours fail. For a merge, use
   `git push origin <branch>` without `-u`. Never delete branches, local or remote.
   Never use `git stash`: its stack is shared across the clone's worktrees
   (worker guide); set work aside with a WIP commit instead.
3. **Resolve conflicts, and only conflicts.** Keep the intent of both sides.
   Do not refactor, rename, reformat or fix anything else, however tempting it
   is: every extra change is code no reviewer has read. If a resolution needs a
   design decision, `ask_orchestrator`, or submit `outcome: blocked` with the question
   in `blocker`.
4. **Look for the conflicts git cannot see.** Two branches can merge cleanly
   and still be wrong together. Most often they both claim the same shared
   counter: database schema version, migration number, wire `schema_version`,
   event kind. Take the value claimed for this issue in the run's
   reservations issue; ask Alice if the claim is missing or conflicts. Any file
   you edit for this is a conflict file.
5. **Validate the combined change.** Run the affected tests and the
   project's non-test repository checks. With no hand resolutions, rely on CI
   for the full suite on the new head. With hand resolutions, also run the
   project's full local suite as its agent instructions define it. CI remains
   the complete gate on every platform the project supports in both cases. Do
   not wait for forge CI before submitting: submit as soon as your own
   validation passes, whatever CI is doing, and say in the result whether CI
   was pending, passed, or had already failed.
6. **Push and read back the head.** After pushing, confirm the change
   request's head from the forge (see the forge appendix). That value is your
   `head_sha`. That read can lag a push by a few seconds: if it does not match
   the SHA you pushed, re-read it before reporting.
7. **Submit a `RebaseResult`** with `submit_result`.

## `RebaseResult`

| Field | Meaning |
|---|---|
| `outcome` | `completed`, `blocked` (needs a decision or someone else's action) or `failed` |
| `summary` | One or two sentences: what you merged in and how it went |
| `pr_url` | The change request (optional; Alice already has it) |
| `head_sha` | The change request's new head, 40 hex characters. Required when `completed` |
| `conflict_files` | Every file you edited by hand during the rebase: conflicts git reported, semantic fixes (step 4), and tests you had to change. Empty only if you edited nothing |
| `resolution_summary` | For each conflict file, what conflicted and how you resolved it. Required when `conflict_files` is not empty |
| `tests` | The validation commands you ran and their status |
| `blocker` | What stopped you, when `blocked` |

## Do not

- Address review findings, add features or make unrelated fixes in a rebase
  task. That is a separate implementer task.
- Squash, reorder or reword the approved commits.
- Report a `head_sha` you have not read back from the change request after pushing.
