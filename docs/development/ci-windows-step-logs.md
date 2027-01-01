# Windows CI step logs (#611)

How to prove, from a completed CI run, that the Windows job's fast
"Run changed test files" step actually ran the changed tests instead of
skipping them. The step's `conclusion` is `success` in both cases; the proof
is in the job log. For what the step is and when it runs, see the Validation
section of [`AGENTS.md`](../../AGENTS.md).

## 1. The job log is available only after the job completes

The changed-test step finishes within minutes, but the job log at
`GET /repos/<owner>/<repo>/actions/jobs/<job-id>/logs` answers `BlobNotFound`
(HTTP 404) until the whole `windows` job is done, about 15–20 minutes later.
Check the job's `status` and `conclusion` first and fetch the log only once
`status` is `completed` — while the job runs there is no log to read, whatever
`gh pr checks` shows for the whole run. The same extraction also works for the
`test` job, which runs its own copy of the step.

## 2. Fetch the log and strip ANSI codes

`gh api` refuses to print a body containing terminal escape sequences: without
`--allow-escape-sequences`, one observed behaviour writes `the response
contains terminal escape sequences; pass --allow-escape-sequences to output it
anyway` into the output file and exits 0, so the file holds an error message
rather than the log, while newer `gh` (verified on 2.97.0 and 2.108.0) writes
the same refusal to stderr and exits 1, leaving the output file empty — so do
not trust the exit code alone, and check both outputs either way. Conversely
an HTTP error (404: `BlobNotFound` while the job is still running, or `Not
Found` for a bad job id) also exits 1 but writes the error body to the output
file, which is then non-empty and holds no refusal text: only requiring the
last `gh` exit status to be 0 rejects that case, so the recipes below check
the exit status, both outputs, and non-emptiness, and print the captured
stderr on failure. Pass `--allow-escape-sequences`, strip the codes
afterwards, and — whichever attempt fetched the log — verify all three
before extracting anything (the check in the recipe below); if the last
`gh` exit status is non-zero, either output holds the refusal text, or the
output file is empty, it does not hold the log: stop and fix the fetch
instead of extracting a summary from it.

The flag is not in older `gh`: it first shipped in `gh` v2.97.0, and earlier
releases reject it as an `unknown flag` (exit 1, usage on stderr) before
fetching anything. On that specific error only, rerun the fetch without the
flag: older `gh` prints the raw log body, escape codes included, and the same
stripping below applies. Do not retry without the flag for any other error.

Write the log to a uniquely named file in your own temporary directory
(`mktemp -d`), never a fixed shared path — other agents may work on the same
machine. The endpoint redirects to Azure blob storage
(`productionresultssa<N>.blob.core.windows.net`), and different jobs in the
same CI run can redirect to different `productionresultssa<N>` hosts (for
example `sa14`/`sa13` in PR #996 and `sa15`/`sa13` in PR #1031), so allow the
specific host the redirect names for each job's download: a sandboxed agent
must allow that host for the fetch, and a `*.blob.core.windows.net` wildcard
may be refused by the harness's auto-mode classifier.

Use the head SHA that CI ran on — the pull request's head (`gh pr view
<number-or-url> --json headRefOid`), not the squash-merge commit — because the
changed-test step only exists on `pull_request` runs:

```sh
D=$(mktemp -d)
RUN=$(gh run list --repo RoboNater/robomate --commit <head-sha> --workflow ci.yml --json databaseId -q '.[0].databaseId')
JOB=$(gh api repos/RoboNater/robomate/actions/runs/$RUN/jobs -q '.jobs[] | select(.name=="windows") | .id')
gh api repos/RoboNater/robomate/actions/jobs/$JOB -q '.status + " " + (.conclusion // "-")'   # must be "completed ..."
gh api --allow-escape-sequences repos/RoboNater/robomate/actions/jobs/$JOB/logs > "$D/windows.log" 2> "$D/gh.err" \
  || { grep -q 'unknown flag' "$D/gh.err" \
       && gh api repos/RoboNater/robomate/actions/jobs/$JOB/logs > "$D/windows.log" 2> "$D/gh.err"; }
rc=$?
# Passes (exit 0, prints nothing) only when windows.log holds the log: it
# requires the last gh exit status to be 0 (rejecting an HTTP error body in
# windows.log, a non-empty file with no refusal text), and fails if either
# output carries the newer-gh refusal above — exit 1 with the refusal on
# stderr, or exit 0 with the refusal written into windows.log — or if
# windows.log is empty. On failure it prints the captured stderr; do not
# extract below when it fails.
[ "$rc" -eq 0 ] && ! grep -q 'the response contains terminal escape sequences' "$D/windows.log" "$D/gh.err" && test -s "$D/windows.log" \
  || { cat "$D/gh.err" >&2; false; }
sed 's/\x1b\[[0-9;]*m//g' "$D/windows.log" \
  | awk '/##\[group\]Run changed_tests_file=/{hdr=1;next} hdr && /##\[endgroup\]/{hdr=0;on=1;next} on && /##\[group\]/{exit} on' \
  > "$D/step.txt"
grep -E ' =+ .*(passed|failed|skipped|error)|SKIPPED \[|FAILED |ERROR |No changed test files' "$D/step.txt"
# Skips per file (a folded [N] adds N), then the skipped files the PR did not
# change; see "Attribute each skip to its file" in section 4.
grep -E 'SKIPPED \[' "$D/step.txt" \
  | sed -E 's/.*SKIPPED \[([0-9]+)\] ([^:]+\.py):[0-9]+: .*$/\2 \1/' \
  | tr '\\' '/' \
  | awk '{count[$1] += $2} END {for (file in count) printf "%4d %s\n", count[file], file}' \
  | sort -k2 > "$D/skips-per-file.txt"
cat "$D/skips-per-file.txt"
gh pr diff <pr-number> --repo RoboNater/robomate --name-only | sort -u > "$D/pr-changed.txt"
awk '{print $2}' "$D/skips-per-file.txt" | sort -u > "$D/skipped-files.txt"
echo "skipped files not changed by this PR:"
comm -23 "$D/skipped-files.txt" "$D/pr-changed.txt"
```

## 3. Anchor on the step's script, not its name

The log groups each step by the first line of its script, not by the step's
name, so the changed-test section starts at
`##[group]Run changed_tests_file="$RUNNER_TEMP/changed-tests"`, not
"Run changed test files". The group echoes the whole script — including
`echo "No changed test files to run."` — which is why a naive grep for that
phrase matches script text instead of output. The `awk` above writes only what
follows the `##[endgroup]` that closes that group to `$D/step.txt`, stopping at
the next `##[group]` (the full-suite step); the `grep` prints its summary and
skip lines.

## 4. What counts as a pass

The step runs `uv run --locked pytest -n auto -rs` on the changed test files
([`.github/workflows/ci.yml`](../../.github/workflows/ci.yml)), so the
extracted lines are the pytest summary and, with `-rs`, skip-reason lines.
Pytest groups skips in that summary: one
`SKIPPED [N] <file>:<line>: <reason>` line per group of skips that share a
location and a reason, with `N` counting the group, and it reports a skip at
the line that raised it. Three consequences make the summary weaker than it
looks:

- `SKIPPED [2]` names a location and a reason but not which parametrized
  cases skipped, so a folded group can hide the material test — the one that
  needs native Windows to be meaningful — among its skips.
- A skip raised in a shared helper or fixture points at the helper's line no
  matter which test skipped through it: two runs can print the identical,
  fully accounted `SKIPPED [1] helper.py:<line>: <reason>` line with the
  material test skipping in one and passing in the other.
- Logs from before `-rs` (run 45109110210 reported `1709 passed, 31 skipped`
  with no reason lines) carry no skip details at all.

The step passed for real when:

- the summary shows the number of tests the changed files contain — count
  them locally with `uv run --locked pytest --collect-only -q <files>` — and
  `0 skipped`; or
- the step's output proves that no reported skip comes from a material test:
  the `SKIPPED [N]` lines account for the summary's whole skipped count (the
  bracketed counts add up to it), every line's reason is understood, and each
  skip's location identifies one specific non-material test — not a shared
  helper, fixture, or folded group, none of which can say which test skipped.

**Attribute each skip to its file before calling it non-material.** CI checks
out the merge ref, which includes `main`'s newer commits, while the step diffs
`PR_BASE_SHA...HEAD` against the PR's recorded base; the list can therefore
contain test files `main` changed since that base, not only the PR's own. In
PR #844 round 1 the step reported `269 passed, 2 skipped`, and both skips were
in `tests/test_start_run.py`, a file that came from `main` through the merge
ref rather than from the PR. The snippet above prints skips per file and then
the skipped files that `gh pr diff <PR> --name-only` does not list. An
unlisted `tests/test_*.py` file whose own test skipped is not material for
this PR; an unlisted `conftest.py` or other helper is still uncertain, because
pytest reports a skip at the line that raised it and an unchanged helper can
hide a changed test's skip — use the native evidence described below. A skip
in a changed file is one the criteria above must account for.

**Per-file pass attribution is not required (owner decision, #1038).** On
2026-12-20 the owner accepted the triage recommendation that the aggregate
pass count plus this per-file skip attribution is sufficient, and that the
changed-test step does not emit per-test outcomes.

The subset also changes order. `-n auto` over only the changed files can
expose a pre-existing ordering bug in an untouched **test** (PR #935): that
run's failure was in `tests/test_agent_launcher.py`, a file the PR changed.
Identify the failing test and the worker order before blaming the PR; the
file alone does not say.

**Compare a changed test's skip with the base run.** When a file the PR
changed has a skip, check whether that test ran at the base before accepting
the skip. Read the base commit's `windows` job with the same extraction, or
the test's skip condition when no base log covers it. A test that ran at base
and skips at head is a coverage loss to report, not an expected skip: in
PR #928 a test moved onto the shared `short_lane_tmp` fixture began skipping
on Windows, the skip was visible and was accepted, and the loss reached `main`
(#943).

When the step's output leaves a material test's outcome uncertain — folded
groups, skips sited in shared helpers or fixtures (including a singleton
whose location names no test), or reason-free logs from before `-rs` — the
summary alone is not evidence. Get positive native Windows evidence before
approving: run the material test on native Windows with verbose per-test
outcomes, for example `uv run --locked pytest <files> -vv`, which prints
`PASSED` or `SKIPPED (reason)` for every node ID, and cite that run.

`No changed test files to run.` means the PR changed no `tests/test_*.py`
file, so the step ran nothing; changed helpers such as `tests/conftest.py` and
`tests/fake_harness.py` run only in the full suite. A summary naming `failed`
or `error` is a failure, not a pass. A green step is not yet a green job: the
step can pass while the full `windows` job fails (PR #833 round 1). In that
round the failing full-suite test was one of the PR's own tests, and it had
passed in the changed-test step, so a changed test can itself pass in the step
and fail later in the full suite (a race); a hanging test elsewhere also fails
only the job. A red job after a green step is therefore not evidence that the
failure is unrelated to the PR. The merge gate requires the whole `windows`
job green on the approved head.

## 5. PowerShell equivalent

The same steps for a Windows agent's shell; the state machine mirrors the
`awk` above:

```powershell
$D = New-Item -ItemType Directory (Join-Path ([IO.Path]::GetTempPath()) (New-Guid))
$sha = '<head-sha>'   # the PR head SHA CI ran on
$pr = '<pr-number>'
$run = gh run list --repo RoboNater/robomate --commit $sha --workflow ci.yml --json databaseId -q '.[0].databaseId'
$job = gh api "repos/RoboNater/robomate/actions/runs/$run/jobs" -q '.jobs[] | select(.name=="windows") | .id'
gh api "repos/RoboNater/robomate/actions/jobs/$job" -q '.status + " " + (.conclusion // "-")'   # must be "completed ..."
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$esc = [char]27
gh api --allow-escape-sequences "repos/RoboNater/robomate/actions/jobs/$job/logs" > "$D/windows.log" 2> "$D/gh.err"
$rc = $LASTEXITCODE
if ($rc -ne 0 -and (Select-String -Quiet -Pattern 'unknown flag' -Path "$D/gh.err")) {
  gh api "repos/RoboNater/robomate/actions/jobs/$job/logs" > "$D/windows.log" 2> "$D/gh.err"
  $rc = $LASTEXITCODE
}
# Fail unless windows.log holds the log: require the last gh exit status to
# be 0 (rejecting an HTTP error body in windows.log, a non-empty file with no
# refusal text), and check both outputs for the refusal — newer gh can refuse
# with exit 1 and the refusal on stderr (leaving windows.log empty), or exit 0
# with the refusal written into windows.log itself — so do not rely on the
# exit code or either output alone. Do not extract below when this throws.
$refused = Select-String -Quiet -Pattern 'the response contains terminal escape sequences' -Path @("$D/windows.log", "$D/gh.err")
if ($rc -ne 0 -or $refused -or (Get-Item -LiteralPath "$D/windows.log").Length -eq 0) { Get-Content -LiteralPath "$D/gh.err"; throw "windows.log does not hold the job log (gh failure, refusal, or empty fetch); see gh.err above" }
$clean = (Get-Content "$D/windows.log" -Raw) -replace "$esc\[[0-9;]*m", ''
$inScript = $false; $collect = $false; $step = @()
foreach ($line in ($clean -split "`r?`n")) {
  if (-not $inScript -and $line -match '##\[group\]Run changed_tests_file=') { $inScript = $true; continue }
  if ($inScript -and -not $collect) {
    if ($line -match '##\[endgroup\]') { $collect = $true }
    continue
  }
  if ($collect) {
    if ($line -match '##\[group\]') { break }
    if ($line -match ' =+ .*(passed|failed|skipped|error)|SKIPPED \[|FAILED |ERROR |No changed test files') { $step += $line }
  }
}
$step
# Skips per file (a folded [N] adds N), then the skipped files the PR did not
# change; see "Attribute each skip to its file" in section 4.
$skips = @{}
foreach ($line in $step) {
  if ($line -match 'SKIPPED \[(\d+)\] ([^:]+\.py):\d+: ') {
    $file = $Matches[2] -replace '\\', '/'
    $skips[$file] = [int]$skips[$file] + [int]$Matches[1]
  }
}
$skips.GetEnumerator() | Sort-Object Name | ForEach-Object { '{0,4} {1}' -f $_.Value, $_.Key }
$prChanged = @(gh pr diff $pr --repo RoboNater/robomate --name-only) -replace '\\', '/'
'skipped files not changed by this PR:'
$skips.Keys | Where-Object { $_ -notin $prChanged } | Sort-Object
```
