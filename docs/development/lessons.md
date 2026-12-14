# Lessons ledger

This is the curated index of robomate's lessons learned. [#3][i3] is the inbox
and the source record: closeout reviews post lessons there as comments, with
evidence. This file says what became of each one, so the next run can find a
lesson and see whether its remedy has shipped.

Each entry is one rule. **Sources** link to the lesson's comment on #3,
labelled by the run's PR and the item number within that comment (`PR 560/1`).
The six lessons from #3's original body, now in [a comment][c3body], are
labelled `#3 body/1`–`/6`. Sources list
separate incidents; a second write-up of the same incident is marked *same
incident*, and a related technique is marked *related*. **Recurred** gives
incidents after the first, and whether a remedy was already available to that
run.

Rank work by consequence, by recurrence after a remedy was available, and by
what prevention costs. Recurrence counts are a rough signal, not a score.

## Dispositions

- **untriaged**: recorded from #3, but no remedy decided yet; triage sets one
  of the dispositions below.
- **applied**: the remedy shipped; the link names where.
- **tracked**: an open issue owns it.
- **planned**: accepted in triage but not filed yet; becomes *tracked* when
  it is.
- **reference**: no change planned. The #3 comment is the record; techniques
  marked *testing doc* move into a testing reference when one is written.
- **retired**: superseded by a later design.

## Updating this ledger

- **Posting.** [#3][i3]'s body says how to post a lesson: check this ledger
  first, then post it as a recurrence, a related lesson or a new lesson.
- **Curating.** In a docs PR, add every lesson from each visible #3 comment:
  - a new lesson gets a new row, or a new source on an existing row;
  - a recurrence goes in the row's **Recurred** cell;
  - a related lesson goes there marked *related*, or broadens the row's rule.

  Use `untriaged` when the remedy isn't decided. After the PR merges, hide the
  covered comments on #3 as *Resolved*.
- **Disposition change.** When an issue is filed, a remedy merges, or a
  decision retires a lesson, update the row and its link.
- This file is a development doc, not a served guide: agents read it when
  triaging lessons or checking whether one is known, not on every operation.
- A periodic triage run follows [`lessons-triage.md`](lessons-triage.md).

## Triage log

One line per triage run, newest first: date, run ID, PR, batch rule, comments
covered, visible comments left on #3.

- 2026-12-11 · run `20261211_7f3dc52f` · [triage PR][triage-20261211_7f3dc52f] · newest 25 visible, widened by 0 ·
  covered 7554722475, 7554723107, 7554723867, 7554724699, 7554725316, 7554726007,
  7554726659, 7628456316, 7628456756, 7628457197, 7628457646, 7628458091, 7628458616,
  7628459551, 7628460108, 7628460625, 7628461154, 7628461649, 7628462176, 7628462717,
  7628463260, 7628463830, 7628464402, 7628464963, 7628465542 · 22 visible left
- 2026-12-09 · run `20261209_c8ee6cdf` · [triage PR][triage-20261209_c8ee6cdf] · newest 25 visible, widened by 1
  (7079436456: the lesson 7257689971 cites it as related) · covered 7079436456,
  7086226457, 7089078596, 7114857325, 7120451815, 7150990161, 7192946629, 7194637903,
  7210637363, 7226617451, 7239198388, 7244409030, 7249958984, 7250425180, 7250745365,
  7257545128, 7257689971, 7257690282, 7259014744, 7259015045, 7259015380, 7259783146,
  7259783418, 7264249962, 7267484725, 7288651578 · 12 visible left
- 2026-12-08 · run `20261208_3c0871aa` · [PR #884][triage-20261208_3c0871aa] · 20 most recent
  visible, widened by 2 (7292063576: the same run's earlier posting, which
  7292225859 continues; 7287017185: the lesson 7299235874 is related to) ·
  covered 7287017185, 7292063576, 7292225859, 7299235874, 7311715924,
  7311716414, 7334376272, 7367989432, 7430387044, 7430387467, 7430387995,
  7430388409, 7430388768, 7457956837, 7457957138, 7457957436, 7457957694,
  7457958090, 7457958500, 7457958809, 7457959125, 7457959623 · 38 visible left

## Verification and evidence

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Read every full SHA in evidence back from the forge | [#3 body/1][c3body] | [PR 463 trailer][c463] (remedy available: lesson only); [PR 884][c884] (the typed result's commit field held an invented expansion of a short SHA; remedy available: shipped in the guides, not followed) | applied: `guides/implementer.md`, `guides/reviewer.md` require the full verified SHA; planned: [triage PR][triage-20261211_7f3dc52f] P1 (the bridge checks a result's SHAs) |
| Before reporting a PR head, confirm every working-tree fix is in the pushed commit (`git status` clean, `git diff origin/<branch>` empty); otherwise the PR's claims describe code the reviewer can't see | [PR 925][c925] | — | planned: [triage PR][triage-20261211_7f3dc52f] P1 |
| Run documented and acceptance commands live; tests that grep for fragments of a command, or call it in-process, are not enough | [#3 body/2][c3body], [PR 259/1–2][c259] | [PR 919][c919r] (an audit script embedded in an investigation doc counted nothing against real telemetry, then missed the `sessions/*-bridge.jsonl` layout; remedy available: AGENTS.md; two review rounds); [PR 917][c917] *related* (a plan's cited columns, streams, state rules and commands are checked against the source, and each acceptance bar names the step that builds its measuring tool) | applied: `guides/implementer.md`, `guides/reviewer.md`, AGENTS.md ("run every script and entry point") |
| Report a smoke run or check that didn't run as not done; quote its real output | [PR 259/1][c259] | [PR 294/4][c294] (remedy available: lesson only) | tracked: [#286][i286] (run-record drift); pilot proposed in [#286 comment][e286]: record tested commit, platform and outcome in the PR record |
| Re-run lint and format after the last edit; report only the final state | [PR 570][c570] | — | tracked: [#286 pilot][e286] |
| Read a test's assertions against the spec, not only whether it passes | [PR 259/3][c259] | — | reference |
| Check that a fix comes from what the PR claims; don't state an unproven root cause; explain a production change made for a test | [PR 379/5–7][c379] | — | applied in part: AGENTS.md ("If production code had to change…"); rest reference |
| Reproduce a failure before accepting its stated cause; statement-of-work advice can be wrong | [PR 86/1][c86], [PR 89/1][c89] | — | reference (AGENTS.md's timing-flake rule covers the flake case) |
| Recounting an audit doesn't verify it; read the call sites. A literal search misses calls that pass the value in a variable | [PR 406/1–2][c406] | — | reference |
| Check closeout reports against telemetry and the forge; compare exact values before reporting a consistency bug | [PR 432/1–3][c432], [PR 474/3][c474] | [PR 449/4][c449] *related* | tracked: [#286][i286]; operator's closeout-review procedure |
| Compare the issue's Tests section with the test diff | [PR 432/5][c432] | [PR 874/2][c874] *related* (the issue asked for a test of each rewritten message, unmet at the first review; tie each changed message to an assertion) | reference |
| Exit 0 is not evidence that a tool call worked | [PR 521/5][c521] | — | reference |
| Dependabot closes alerts about a minute after the merge; wait and recheck | [PR 539][c539] | — | reference |
| Reading retained evidence beats reading the summary | [PR 390/5][c390] | — | reference |
| Before running a command by hand to see it refused, compute that the input is over the limit, and run it where a wrong input does no harm (prefer calling the check, or a test with later steps stubbed) | [PR 793/1][c793] | — | reference: the sandbox stopped the one incident, and the worker guide already forbids the hub launch it risked |
| Mark an acceptance item met only on evidence checked at that head: a way the change could break a stated rule is reproduced, ruled out or reported as a finding ("minor" decides blocking, not reporting); a retired file the issue names is read at its last version before accepting that a replacement covers it | [PR 756/2][c756], [PR 780/2][c780] | — | tracked: [#898][i898] (P2 of [PR #896][triage-20261209_c8ee6cdf]) |
| Reread a reworded sentence in its final form for meaning: a word-ban search can pass while the text implies the wrong actor (never qualify a negated rule by role), and a softened claim must keep the measured value its record gives | [PR 641/1][c641] | [PR 773/2][c773] *related* (a reworded evidence sentence misstated the measured value) | reference: each found in review at one round; nothing reached `main` |
| When a change must leave the default path unchanged, compare base and head output byte for byte with each environment input it reads set and unset | [PR 778][c778] | [PR 934][c934] *related* (routing more cases into a stricter refusal path turned `stop` on a fully exited group from exit 0 into exit 4; a scratch probe against base found it as a blocking finding) | reference: each found in review at one round; nothing reached `main` |
| Build the 250 ms latency-run list from `git diff --name-only` against the base, and finish those runs before posting the review | [PR 768/1][c768] | — | reference: cheaper to repeat than to carry (an edited review comment) |

## Tests that can fail

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Show a regression test fails without the fix, in a checkout like CI's, on the test's own behavioural assertion: restore every file the tests depend on, and keep new names and test-facing signatures while reverting only the behaviour | [PR 266][c266] item 3, [PR 306/2][c306] | [PR 379/1][c379], [PR 466/1][c466] (no remedy until #467); [PR 457/2][c457] *related*; [PR 789][c789r] (rename), [PR 792/3][c792] (signature), [PR 830][c830] (half-restored checkout), [PR 688/1][c688] (a name the fix added and a test monkeypatches; `AttributeError` at setup) *related* (remedy available: the guides' "own assertion" clause caught each, at one extra mutation run) | applied: [#467][i467] / PR #484 (generic rule in `guides/reviewer.md` and `guides/implementer.md`; the concrete copy recipe in [`regression-check.md`](regression-check.md)); tracked: [#892][i892] (P8 of [PR #884][triage-20261208_3c0871aa]) (minimal-mutation recipe) |
| A condition wait that is already true makes the test vacuous; run a test with its feature off | [PR 379/2][c379], [PR 432/7][c432] | — | applied: [#381][i381] (`testing-time-and-waits.md`) |
| Give each negative case input that breaks only the rule under test; with overlapping safeguards, neutralize the fallback to isolate the layer a test claims to cover | [PR 494/2][c494], [PR 521/4][c521] | — (both found by the #467 check working in review); [PR 765][c765r] (one exit code for every fake call hid a dropped check; remedy available: shipped in `guides/reviewer.md` step 4, which caught it in review after the implementer's first head missed it) | applied: [#588][i588] (`guides/reviewer.md` step 4; repair checklist in `testing-time-and-waits.md`) |
| Prove a nested pytest inherited the warning policy by injecting a warning | [PR 466/4][c466] | — | reference ([`testing-patterns.md` §3](testing-patterns.md#3-nested-pytest), [#589][i589]) |
| A test message that avoids the old wording proves type-based detection | [PR 274][c274] item 2 | — | reference |
| A test that checks a document for required or forbidden text must search only the section that carries the requirement, anchored so it fails if the section moves. Prove it by mutation: required text placed only outside the section must fail; forbidden text inside the section must fail, and outside it must pass | [PR 586/1][c586] | [PR 788/1][c788] (a rule stated twice: restoring the base file failed, deleting one copy didn't; remedy available: lesson only) | tracked: [#888][i888] (P4 of [PR #884][triage-20261208_3c0871aa]) (shared section helper, per-copy mutation recipe) |
| A new launcher preflight needs a stub in every subprocess test; don't re-root fixtures to dodge a host-path check (a sandbox's `/tmp` can exist and be read-only), and leave the real check to one test that probes and skips with a reason | [PR 550/2][c550] | [PR 793][c793r] (remedy available: shipped in [`testing-patterns.md` §2](testing-patterns.md#2-testing-the-real-child-environment), [#589][i589], not followed; green CI missed a read-only `/tmp`); [PR 773/1][c773] *related* (a stub of a widened call must record and assert the new argument; found by the reviewer's mutation check) | reference ([`testing-patterns.md` §2](testing-patterns.md#2-testing-the-real-child-environment)); applied: [#889][i889] / PR #928 (P5 of [PR #884][triage-20261208_3c0871aa]; `tests/test_test_hygiene.py` fails on a hard-coded `/tmp` root, and conftest's `short_lane_tmp` is the one probe) |
| Set up test state through the path production takes, and leave unset in the test what production may leave unset: a store shortcut or a pinned identity variable supplies what the real path is responsible for | [PR 806/1][c806] | — | tracked: [#891][i891] (P7 of [PR #884][triage-20261208_3c0871aa]) |
| Reverting the whole fix isn't enough: mutate each part on its own (each check in a fix's condition, each change of a multi-change fix, each member of a set a test claims to cover), and report the matrix. Give fixtures inputs that reach each check, assert every expected member by name, mutate fakes as well as production code, and write no assertion that cannot fail | [PR 630][c630], [PR 716/2][c716], [PR 738/1][c738] | [PR 768][c768s] *related* (the assertion accepted any one member; the behaviour to remove was in the fake; remedy available in part: #588's reviewer mutation check found it) | tracked: [#892][i892] ([comment][e892], P5 of [PR #896][triage-20261209_c8ee6cdf]) |
| A fake for an external tool, or a fixture for its configuration, encodes the author's assumption: run the code once against the real tool for each distinct query or configuration layer, in a disposable home | [PR 765/1][c765], [PR 766/1][c766] | earlier, as techniques: [PR 419][c419], [PR 521/3][c521] *related*; [PR 922][c922] (PR #845's log-viewer fixture assumed a failed Codex MCP call fills `error.message`; real events carry `error: null` and the reason in `result.content`, so the viewer showed no reason on `main` until #904; the fixture predates this row; PR #922 mirrors captured events) | reference: each found in review at part of one round; the earlier rows were techniques only. PR 922's merged defect stays reference: #904 / PR #922 fixed it from captured events, no cheap check tells a hand-written fixture from a captured one, and a guide rule costs context on every run for one merged defect |

## Search for copies and consumers

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| When a shared rule, instruction, name, field, query or validator changes, search for its copies and trace its callers and readers of persisted data; when a check covers a set (for example every place that sets an environment variable), find its producers by searching, not from a hand-kept list; report out-of-scope instances separately | [#3 body/5][c3body], [PR 306/1][c306] | [PR 410/1][c410], [PR 449/2][c449], [PR 560/2][c560] (lesson only); [PR 586][c586r] (producers of a set; no remedy until [#600][i600]; found in review, reported as [#592][i592]); [PR 283/1][c283], [PR 284/4][c284], [PR 494/1][c494], [PR 474/1][c474] *related*; [PR 839][c839] *related* (inverse operation; row below); [PR 763/1][c763] (a shared helper's new early return; remedy available: AGENTS.md), [PR 773][c773r] (a hit set aside as historical was a live procedure and reached `main`; the set's other members were untested; remedy available), [PR 780/1][c780] (a copy that calls itself verbatim was left unchanged; remedy available; [#782][i782] / PR #820 now tests that block); [PR 760/1][c760] *related* (a new combination of states; an unchanged shared lookup returned the wrong row); [PR 874/1][c874] (four copies of rewritten hub messages left unchanged; the reviewer found them by searching for the phrases, and the fix moved them into shared constants; remedy available), [PR 933][c933] (prose in `agent-recovery.md` describing the changed sandbox grants; remedy available; the comment proposed broadening the deleted-file row instead) | applied: [#588][i588] (AGENTS.md "Changing things"; a reviewer groups instances of one defect into one finding) and [#600][i600] (AGENTS.md builds a checked set by searching for its producers; `guides/reviewer.md` re-runs the search); tracked: [#886][i886] ([comment][e886], P4 of [PR #896][triage-20261209_c8ee6cdf]: list each hit left unchanged, with its reason) |
| A new branch or inverse operation of a shared tool (uninstall, remove, a role-specific branch) must apply the original's guards, wrappers and identity updates: compare it with the original side by side, and test it with two consumers of the shared resource | [PR 839][c839], [PR 806/1][c806] (new branch skipped the telemetry wrapper) | — | tracked: [#891][i891] (P7 of [PR #884][triage-20261208_3c0871aa]) |
| Treat a deleted or retired file or command as a shared name: grep for every deleted name (error messages, docstrings, install text), not only the issue's alias pattern; an issue that names files checks they still exist at the base | [PR 749/1][c749] | [PR 788/2][c788] *related* (the issue side; cost nothing) | tracked: [#899][i899] (P3 of [PR #896][triage-20261209_c8ee6cdf]) |
| A new assignment field must be tested all the way to the worker | [PR 348/1][c348] | — | applied: [#351][i351] |
| Check a roadmap decision against every place #2 names the issue | [PR 405][c405] item 2 | [PR 406][c406] (same day; lesson not yet posted) | retired: [#408][i408] removed roadmap edits from ordinary runs |

## Windows and cross-platform

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Generated and byte-compared files need `eol=lf`, and checks should normalize line endings on every input | [PR 584][c584] | earlier: `guides/**`, two [#4][i4] items; [PR 86/1][c86], [PR 86/3][c86], [PR 89/7][c89] *related* | applied: [#587][i587]; [#590][i590] adopted repository-wide LF with CRLF for Windows batch scripts. Native Windows: fresh clone 449 → 0 CRLF working copies; existing checkout 449 → 448 after switching, clean status. Use an ordinary pull; for an all-LF checkout, use a fresh clone, never a forced rewrite. |
| On Windows, a venv `python.exe` starts the real interpreter as a child, so the recorded PID isn't `Popen.pid` | [PR 86/2][c86] (second, after #40 / PR #57) | [PR 476/1][c476] (remedy available: lesson only) | reference ([`testing-patterns.md` §1](testing-patterns.md#1-windows-process-identity-and-liveness), [#589][i589]) |
| `os.kill(pid, 0)` sends Ctrl-C on Windows; use `process_alive` | [PR 472/3][c472] | — | applied ([`testing-patterns.md` §1](testing-patterns.md#1-windows-process-identity-and-liveness), [#589][i589]): native probe in `agent_hub_common.registry` and `tests/fake_harness.py`; launcher tests assert the Windows path never sends signal 0 |
| Isolate both user config directories in tests; run platform-branched paths on both platforms | [PR 284/1][c284] | [PR 925][c925p] *related* (simplifying a helper dropped its Windows Git Bash branch; found at the first review) | applied: conftest `isolated_machine_state` |
| Name the platform a local test count comes from; local counts can't speak for skipped platform cases | [PR 284/1][c284] | [PR 344/6][c344] (lesson only); [PR 928][c928] *related* (adopting a shared skip-capable fixture moved a test from running on Windows to skipping there; the review saw the skip and accepted it, and the loss reached `main`) | tracked: [#286 pilot][e286] records platform; [#943][i943] restores the lost test; planned: [triage PR][triage-20261211_7f3dc52f] P4 (comment on [#890][i890]: compare a changed test's Windows skip with base) |
| Approve Windows-only code only after Windows CI or native evidence on that head | [PR 476/5][c476] | [PR 840/2][c840] *related* (Alice's assignment said not to wait; the reviewer followed the guide and waited) | applied: [#588][i588] (`guides/reviewer.md` approval decision; materiality criteria in [`AGENTS.md`](../../AGENTS.md) Validation); orchestrator side: PR #848 ([#737][i737]) forbade only a non-material declaration, and [#900][i900] now forbids a materiality statement or hint in either direction and a CI-wait instruction, with a hub warning when a review assignment repeats one |
| Text printed from served guides needs console-encoding coverage (cp1252) | [#3 body/6][c3body] | [#589 comment (PR 641)][e589]; [PR 792/4][c792] *related* (`python -S`, not `-I`, keeps `PYTHONIOENCODING`) | tracked: [#890][i890] (P6 of [PR #884][triage-20261208_3c0871aa], the `-S` note); reference ([`testing-patterns.md` §4](testing-patterns.md#4-windows-text-decoding-cp1252), [#589][i589]) |
| `mypy --platform` reproduces a platform-only failure | [PR 86/6][c86] | [PR 89/3][c89] *same day, related*; [PR 934][c934m] *related* (`pytest.mark.skipif` doesn't narrow types for Windows `mypy`; put the OS guard in the test body) | reference (testing doc candidate) |
| Don't monkeypatch `os.name` on Windows Python 3.12 | [PR 86/4][c86] | — | reference (testing doc candidate) |
| Git for Windows `bin/bash.exe` is a forwarding launcher; log argv at every hop; PowerShell treats typographic quotes as quotes | [PR 344/1–2, 4][c344] | — | reference |
| Python stand-ins don't certify a real npm `.cmd` shim | [PR 463/5][c463] | — | tracked: [#346][i346] |
| PowerShell pipelines garble UTF-8 issue bodies | [PR 283/3][c283] | — | applied: [#255][i255], `editing-shared-bodies.md` |
| Codex on Windows starts outside the working directory; calling WSL from Git Bash | [PR 86/7][c86], [PR 89/8][c89] | — | reference |
| After a Windows process-tree kill, a descendant can still hold an inherited handle briefly; give a child's log or stderr a delete-on-close temporary file instead of deleting it after the kill | [PR 823/1][c823] | — | applied: PR #823; tracked: [#890][i890] (P6 of [PR #884][triage-20261208_3c0871aa]) (recipe) |
| A listening socket the parent keeps across hard-killed, restarted Windows children needs a selector event loop; the proactor rejects a socket an earlier child registered (WinError 87) | [PR 824/1][c824] | — | applied: PR #824 (`tests/test_resume.py`); tracked: [#890][i890] (P6 of [PR #884][triage-20261208_3c0871aa]) (recipe) |
| On Windows an inherited stdout handle lacks the CRT `O_APPEND` flag and `open('a')` isn't atomic across processes: a writer sharing a file opens its own `O_APPEND` handle and writes each line under a lock; test with the real writers and lines over the buffer size | [PR 833/1][c833] | — | applied: PR #833 (`internal/log_append.py`); tracked: [#890][i890] (P6 of [PR #884][triage-20261208_3c0871aa]) (recipe) |
| On Windows' proactor loop an `accept` error closes the listening socket while `is_serving()` stays true; check the listener's `fileno()` for liveness | [PR 840/1][c840] | — | applied: PR #840 (`agent_hub.main`); root cause tracked: [#851][i851]; tracked: [#890][i890] (P6 of [PR #884][triage-20261208_3c0871aa]) (recipe) |
| Attribute each pass and skip in the Windows "Run changed test files" step to its file: CI tests the merge ref, so the step also runs files `main` changed | [PR 844/1][c844] | [PR 749/2][c749] *related* (a red full-suite step after a green changed-tests step: an untouched test failed and a rerun passed; the flake is tracked in [#751][i751]); [PR 935][c935] *related* (running only the changed files under `-n auto` changed test order and exposed a pre-existing ordering bug in an untouched test) | tracked: [#890][i890] (P6 of [PR #884][triage-20261208_3c0871aa]) (`ci-windows-step-logs.md`); planned: [triage PR][triage-20261211_7f3dc52f] P4 (evidence for #890) |
| A subprocess started from inside a live MCP stdio process (bridge join, tool handlers) passes `stdin=subprocess.DEVNULL`: on native Windows the child inherits the stdio pipe and blocks, and the changed-test step can pass while the full suite hangs | [PR 864/1][c864] | — (earlier: the #65 Windows stdin deadlock fix) | planned: [triage PR][triage-20261211_7f3dc52f] P2 (a test that every subprocess call passes `stdin`) |
| A test that asserts a printed command line doesn't hard-code POSIX quoting: the launcher's `command_line` renders PowerShell quoting on Windows; assert the words, or compare with the helper's own output | [PR 930][c930] | — | reference: loud (the Windows changed-test step failed) |
| On Windows an atomic replace (`os.replace`) still races readers: the replaced file briefly can't be opened (`PermissionError`), so a reader retries with a bound; test it by holding a no-share `CreateFileW` handle until the reader's own denied read | [PR 931][c931] | — | applied: PR #931 ([#902][i902]); planned: [triage PR][triage-20261211_7f3dc52f] P4 (recipe, comment on [#890][i890]) |
| A PID-reuse identity uses only fields the process can't change: on Linux `pid` plus `/proc/<pid>/stat` `starttime`; `comm` changes on `execve` and `PR_SET_NAME`; keep the name only where the start time is coarse (the `ps lstart` fallback) | [PR 932][c932] | — | reference: applied in PR #932; found in review at one round |

## Shell and forge CLI

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Edit a shared issue or PR body so that a failure writes nothing | [PR 78/1][c78] | — | applied: AGENTS.md, PR #82, `editing-shared-bodies.md` |
| `set -e` doesn't stop a sequence in Claude Code's Bash tool | [PR 236/2][c236] | — | applied: [#255][i255] |
| `gh -q .body` appends a newline | [PR 236/7][c236] | [PR 789/2][c789] (remedy available: shipped; the procedure was cited but not followed) | applied: `editing-shared-bodies.md`; tracked: [#885][i885] (P1 of [PR #884][triage-20261208_3c0871aa]) (a script for the procedure) |
| Don't pipe a check through `tail` or `head`; redirect to a file and check `$?` | [PR 789/1][c789] | same run, two agents in both rounds, and on PR #788 (remedy available: AGENTS.md text) | applied: AGENTS.md Validation; tracked: [#885][i885] (P1 of [PR #884][triage-20261208_3c0871aa]) (a validation script) |
| Pass Markdown bodies to `gh` from a file | [PR 294/5][c294] | [PR 560/3][c560] (lesson only) | applied: [#563][i563] (`guides/forge/github.md`, `guides/forge/gitlab.md`, `guides/forge/orchestrator-github.md`, `guides/forge/orchestrator-gitlab.md`) |
| A shared `/tmp` collides across runs | [PR 78/2][c78] | — | applied: [#81][i81] |
| `gh pr view --json headRefOid` lags a push | [PR 78/4][c78] | — | applied: PR #82, forge appendices |
| `addopts = "-q"` hid pytest counts | [PR 78/5][c78] | — | applied: PR #82 |
| `gh pr merge --delete-branch` can delete another worktree | [PR 449/1][c449] | — | applied: PR #449 (no `--delete-branch`) |
| Ancestry doesn't prove a squash merge | [PR 449/3][c449] | — | applied: `robomate clean`, PR #449 |
| A CI wait loop decides "done" from the check states, not `gh pr checks`' exit code (8 while pending, 1 once a check failed), and reports progress between bounded waits | [PR 670/1][c670] | — | applied in part: `guides/worker.md` progress cadence during long waits (#170, PR #294, which predates the run: remedy available); the exit-code part reference |
| `--admin` can't merge past a failing required check; re-run the job | [PR 550/3][c550] | — | reference |
| Script files for multi-hunk edits; `pgrep -f` matches its own loop; `cd dir && cmd &` backgrounds the `cd`; `git stash` with a path (unconfirmed) | [PR 86/5][c86], [PR 89/9][c89], [PR 236/3][c236], [PR 306/5][c306] | — | reference |

## Main moved, rebase and merge

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Run counter-sensitive or schema-sensitive tests on a scratch merge with `main`; a clean textual merge can still be a semantic conflict | [PR 294/1][c294], [PR 494/1][c494] | — | reference (scratch-merge technique) |
| Recheck `main` immediately before approval | [PR 237/1][c237] | — | reference (the roadmap part is retired) |
| `git show --remerge-diff` shows whether a merge has hand edits | [PR 494/3][c494] | — | reference |
| In a REBASE, merge `origin/main` rather than force-pushing, and cite `git range-diff` to show the approved commits unchanged (related to the row above) | [PR 845][c845] | — | applied: `guides/rebase.md` (prefers the merge; `range-diff` makes `conflict_files: []` checkable) |
| `base_behind_main` triggers REBASE even when GitHub says clean; a clean rebase merges without re-review by design | [PR 459/4][c459], [PR 474/2][c474] | — | reference |
| Plan for a REBASE and a CI re-wait before merge | [PR 283/5][c283] | [PR 348/6][c348]; [PR 864/2][c864] (`main` moved twice after approval, once during an operator-authorized extension; 5 h 04 min against 180; lesson only) | reference |

## CI failures and flakes

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Read the failed step and compare its signature with the change before assigning a repair; an identifiable infrastructure failure justifies a re-run; a passing same-head re-run alone leaves the cause unresolved | [PR 344/3][c344], [PR 472/1][c472] | [PR 344/7][c344], [PR 410/2][c410] (infrastructure); [PR 348/4][c348], [PR 466/2][c466] *related* | applied: [#588][i588] (`guides/orchestrator.md` `ci == fail` route) |
| Transient license-download failures | [PR 344/7][c344] | [PR 410/2][c410] | applied: [#417][i417] (retry) |

## Requirements and scope

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Requirements live in issue comments too; retrieve the discussion and carry its acceptance items into the review checklist | [PR 432/6][c432] | [PR 457/1][c457] | applied: [#588][i588] (forge appendices read the body and full discussion; `guides/reviewer.md` step 3 carries comment acceptance items) |
| Agreed deferrals and operator-only work need a live tracking URL before `Closes #N` closes the source | [PR 457/1][c457], [PR 459/3][c459] | [PR 784][c784] *related* (row below) | applied: [#588][i588] (`guides/reviewer.md` step 5; FOLLOW-UP route in `guides/orchestrator.md`, operator-only work goes to an `operator-run` issue) |
| A check that triage removed from merge acceptance still needs an open home where its sign-off is recorded | [PR 784][c784] | [PR 792/1][c792] (lesson only); [PR 788/3][c788] (a next-run observation left with no open home after #736 closed; remedy available: lesson only) | tracked: [#887][i887] (P3 of [PR #884][triage-20261208_3c0871aa]) (operator chooses the rule) |
| Map every numbered issue item, including items added in comments, to the diff in a PR-description table; the reviewer checks the table against the issue | [PR 816/1][c816] | — | tracked: [#886][i886] (P2 of [PR #884][triage-20261208_3c0871aa]) |
| Ask the operator once, with the complete final recipe and its inputs (pins, exclusion files, environment variables); ask again before committing a recipe that differs | [PR 755/1][c755] | — | reference: one incident, about 40 minutes |
| An unmet explicit acceptance item is blocking; pass the statement of work verbatim | [PR 294/2–3][c294] | — | applied: [#296][i296], [#297][i297] |
| A plan must not name an unreserved shared counter; reserve before use | [PR 236/1][c236], [PR 259/5][c259] | — | applied: [#409][i409], AGENTS.md |
| A new mandatory step must say when it applies; define every term an agent must act on | [PR 484/2–3][c484] | — | reference |
| Don't name `get_role_guide` as the pre-merge check for a guide change; use `guide_response` from the PR checkout | [PR 484/1][c484] | — | reference |

## Orchestration and agents

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Fetch the role guide on every assignment, including closeout | [PR 560/1][c560] | [PR 932][c932r] (the reviewer skipped it on a round-2 re-review assignment, per bridge telemetry; remedy available: the worker guide already required it; no cost recorded) | applied: the closeout source rejection links the closeout guide ([PR #615](https://github.com/RoboNater/robomate/pull/615)); [#564][i564] / PR #874 (agent-facing errors say what to fix); open idea in [#564 comment][e564]: trial delivering the guide with the assignment if skips keep costing work |
| Resume a crashed Alice with `takeover=true`, then reconcile | [#3 body/4][c3body] | — | applied: `guides/orchestrator.md`, recovery docs |
| Name the event that sources CLOSE-OUT | [PR 274][c274] item 3 | — | applied: [#275][i275] |
| A small implementer model stalled on design-heavy work; repeated unresolved questions mean Alice should inspect progress | [PR 521/1][c521] | — | reference (#434 covers the mistyped-ID spin) |
| Recovery by accident isn't recovery; check a stuck agent's calls, not its latest output | [PR 432/3–4][c432] | — | applied in part: [#434][i434] |
| Nonblocking findings are worth a fix cycle | [PR 560/4][c560] | — | applied: `guides/reviewer.md`, operator decision |
| To hold a ready PR's merge for a condition outside the workflow, Alice escalates with `ask_user`; the hub refuses `check_merge_gate` while escalated, so the hold survives restarts | [PR 586/2][c586] | — | reference: one occurrence, and the hub's refusal while escalated is already the mechanical hold |
| Never write an issue item as a decision for the orchestrator; when one arrives, route it (the implementer proposes, or `ask_user`) and list it as outstanding if still open at closeout | [PR 816/2][c816] | — | tracked: [#886][i886] (P2 of [PR #884][triage-20261208_3c0871aa]) |
| Check that the target issue is still open, and not delivered by a merged PR, before the first IMPLEMENT | [PR 830 duplicate run/1][c830d] | — | applied: [#849][i849] / PR #858 (`start-run` refuses it) |
| Escalate a finding whose fixes keep missing | [PR 344/5][c344] | — | reference (the orchestrator guide escalates repeated disagreement) |
| Cite the operator question id wherever authority is claimed | [PR 390/3][c390] | — | reference |
| `Closes #N` on an evidence-only PR closes the issue early | [PR 390/4][c390] | [PR 715/1][c715] *related* (row below) | tracked: [#389][i389] |
| A PR body never puts a closing keyword (close, fix, resolve and variants; on GitLab also implement) before an issue the PR must not close, even in prose; check the forge's closing-issues list against the intended `Closes` set before merge | [PR 715/1][c715] | [PR 896][c896] (a warning, `closes #3`, and a quoted example, `resolve #465`, closed both on merge until the operator reopened them; remedy available: this row and `lessons-triage.md`'s "include no `Closes #3`", not followed) | tracked: [#897][i897] (P1 of [PR #896][triage-20261209_c8ee6cdf]; its comments record the PR 896 incident) |
| State what each role decides and what it doesn't, and name the actor for every decision (who proposes, who checks) | [PR 641 pattern/1–4][c641p] | — | applied: PR #641 (`docs/mvp-spec.md` §5 role principle and decision-ownership table; AGENTS.md "What this is") |
| After an approval that needs no further task, or the operator's authorization to continue, the next hub read is `check_merge_gate`; wait only for what it reports | [PR 765/2][c765] | [PR 919][c919] *related* (after the operator authorized continuing past `ci_watch_expired`, Alice went back to `wait_for_event`; the hub had deleted the CI watch, so no `ci_settled` came, and an approved green head waited about 48 minutes until the operator interrupted; remedy available: `guides/orchestrator.md`) | tracked: [#937][i937] (re-arm the CI watch); planned: [triage PR][triage-20261211_7f3dc52f] P3 (comment on [#937][i937]: one hub nudge for both cases, the operator's idea from PR 765/2) |
| After a NONBLOCKING result that moves the head, RE-REVIEW before the FOLLOW-UP for a declined finding; after a clean REBASE, re-check the gate on the new head | [PR 688/4][c688] | — | reference: the orchestrator did it right; `guides/orchestrator.md` NONBLOCKING and REBASE cover it |
| Check typed result payloads before submitting | [PR 476/6][c476] | [PR 821 and 823][c476r] (three shape errors outside #478's scope, each retried within seconds) | applied: [#478][i478] (ReviewerResult finding IDs); other shapes reference: the hub's schema validation rejects them with a clear error, at one retry each |
| An agent's own memory doesn't carry to the next run | [PR 78/3][c78] | — | reference |
| Check when a shared-body edit happens, not only what it says | [#3 body/3][c3body] | — | reference |
| Plan bookkeeping needs an owner; coordinate parallel planning PRs | [PR 78/7][c78], [PR 237/2][c237] | — | reference |
| Pairing waits, single-worker starts, idle workers, wall-time budgets | [PR 86/8][c86], [PR 89/6][c89], [PR 89/10][c89], [PR 379/8][c379] | — | reference |
| Grant filesystem access only from run-assigned metadata | [PR 521/2][c521] | — | reference |

## Harnesses and sandboxes

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Codex's legacy `read-only` sandbox turns networking off: a read-only agent that reads the forge needs a named read-only profile with networking on, checked against managed requirements | [PR 815/1][c815] | — | applied: PR #815 (`check_post_run_codex_policy`, `agent-recovery.md`) |
| On native Windows, choose the Codex sandbox backend separately from the filesystem permission profile (related to PR 86/7) | [PR 815/2][c815] | — | applied: PR #815 |
| State a containment claim with the reach and version that were measured; name the tools and link the evidence | [PR 821/1][c821] | — | reference: applied in PR #821; re-measuring newer `agy` versions is tracked in [#783][i783] |
| Carry how an agent was launched to the hub explicitly; a manual bridge's fallback wait profile looks the same as a launched agent's | [PR 847/1][c847] | — | reference: applied in PR #847; the durable profile record is tracked in [#852][i852] |
| In the Claude Code sandbox, run `git worktree add` and `remove` unsandboxed, giving the absolute `$TMPDIR` path the sandbox prints | [PR 667/1][c667] | — | applied: [`regression-check.md`](regression-check.md) (`git worktree add` fallback outside the sandbox; never `cd "$TMPDIR/…"` across sandbox modes) |
| In the Claude Code sandbox each Bash call has its own network: start, check and stop a smoke hub in one script | [PR 667/3][c667] | — | applied: [#668][i668] / PR #735 (`guides/worker.md`, [`smoke-hub.md`](smoke-hub.md)) |
| In sandboxed Claude Code Bash on Linux, a background job (`&`, `nohup`) dies when the call returns: probe the route or run long validation in the foreground | [PR 738/2][c738] | [PR 768][c768r] (`nohup`; remedy available: the worker guide's probe rule; a progress note said the suite was running when it wasn't); [PR 873][c873] *related* (a bounded foreground polling loop of 600 s or more was moved to the background; keep each foreground poll under the tool timeout) | tracked: [#774][i774] (its body records both incidents) |
| A guide's "cannot in the sandbox" may hold only for the default grants | [PR 780/3][c780] | — | applied: [#395][i395] / PR #933 (Linux uv and gh cache write grants, the guides' `.claude/` placeholder note) |
| In a sandbox that hides SSH keys, read forge git state over HTTPS: fetch a PR head from `https://github.com/<repo>.git refs/pull/N/head`, and check a remote branch with `gh api repos/<repo>/branches/<ref>` (404 means absent) | [PR 920, 934][c920] | — (7 of 16 post-run reviews in one batch hit it) | tracked: [#945][i945] (the post-run prompt's bare `git ls-remote`); the technique reference |
| A Windows CI step-log download names the specific `productionresultssa<N>` blob host; the auto-mode classifier refuses a `*.blob.core.windows.net` wildcard | [PR 935][c935r] | — (remedy available: [`ci-windows-step-logs.md`](ci-windows-step-logs.md) already said so, not followed) | applied: `ci-windows-step-logs.md`; reference: loud and self-correcting |

## Test techniques

See [`testing-patterns.md`](testing-patterns.md) for Windows processes, child
environments, nested pytest and Windows text decoding, and
[`testing-time-and-waits.md`](testing-time-and-waits.md) for clocks and waits.

| Lesson | Sources | Disposition |
|---|---|---|
| Test the actual child environment and harness profile, not only argv; resume through the real guards | [PR 463/1–3][c463] | reference ([`testing-patterns.md` §2](testing-patterns.md#2-testing-the-real-child-environment), [#589][i589]) |
| Nested pytest: fresh session, real config via `-c`, own `--basetemp`, `LIVENESS_S` bound | [PR 466/3–4][c466], [PR 459/5][c459] | reference ([`testing-patterns.md` §3](testing-patterns.md#3-nested-pytest), [#589][i589]) |
| A behaviour that reads the working directory makes results depend on where the suite runs | [PR 459/1][c459] | applied: [#461][i461] |
| A check of a harness's config must resolve its relocation variable; a Codex TOML key isn't a server entry | [PR 535][c535] | reference ([`testing-patterns.md` §2](testing-patterns.md#2-testing-the-real-child-environment), [#589][i589]) |
| Ask the real OpenCode CLI for effective permissions | [PR 521/3][c521], [PR 872][c872] *related* (evaluate permission rules last-match-wins, as `test_opencode_v2_doctor_grants_selected_roots` does, so a test checks rule order) | reference |
| Drive transport code once against a real misbehaving local server | [PR 419][c419] | reference (testing doc candidate) |
| Carry a total deadline through every transport phase; a concurrency cap can starve healthy peers | [PR 266][c266] items 1–2 | reference |
| Set `dispatcher.operator_token` after the app's lifespan starts | [PR 345][c345] | reference (testing doc candidate) |
| Hold caps: `max_wait_s` and `TEST_WAIT_S` in test hubs; run the probe at 100 ms | [PR 379/3–4][c379] | applied in part: `probe-100` CI job |
| Give each future-dated record its own "now"; pin a bad float base to reproduce a rounding flake | [PR 306/4][c306], [PR 405][c405] item 1 | reference ([`testing-time-and-waits.md`](testing-time-and-waits.md#clock-techniques-for-fixtures-and-edge-cases), [#589][i589]) |
| Capture the real `monotonic` at import; a one-shot watchdog doesn't bound a resume loop | [PR 472/2, 4][c472], [PR 476/3][c476] *same incident* | applied: [#475][i475]; reference ([`testing-time-and-waits.md`](testing-time-and-waits.md#clock-techniques-for-fixtures-and-edge-cases), [#589][i589]) |
| A fake harness must not inherit production retry budgets | [PR 463/4][c463] | applied: [#464][i464] |
| Normalize Markdown whitespace in content tests | [PR 410/4][c410] | reference |
| Test follow and tail at the first EOF: append while a result is settling, split a write at a blank line, interrupt the real CLI | [PR 792/2][c792] | reference (applied in PR #792) |
| Bring a stored and an in-memory timestamp to the stored precision before comparing them (related to PR 306/4) | [PR 846][c846] | reference (applied in PR #846) |
| A SQLite CHECK constraint is permanent; rowid order must survive table rebuilds; generated names pass the full validator; fail closed | [PR 259/4][c259], [PR 306/3][c306], [PR 348/2–3][c348] | reference |
| Mutation-check from a scratch copy with the workspace venv and the copy's `packages/*/src` first on `PYTHONPATH`; confirm each patched module loads from the copy | [PR 667/2][c667] | applied: [`regression-check.md`](regression-check.md) |
| For a packaging change, a sandboxed reviewer can mutation-check by `uv tool install` of the mutated copy into a fresh `UV_TOOL_DIR`, when PyPI is allowed per command | [PR 755/2][c755] | reference |
| A wait whose synchronous poll outlasts its timeout returns without suspending, and a caller that retries at once starves the loop, in-test `asyncio.timeout` included; confirm a suspected hang with an external `timeout` | [PR 716/1][c716], [PR 875][c875] *related* (reproduce it deterministically: advance the frozen clock inside the synchronous poll, and bound the retries in a finite loop so the regression fails on a peer-progress assertion) | applied: [#717][i717] / PR #875 (the hub helper yields); the external-`timeout` and frozen-clock techniques reference (testing doc candidate) |
| A test that freezes the clock and stubs a sleep, wait or child run must advance the clock in the stub by the time it stands in for | [PR 728/1][c728] | reference (testing doc candidate) |
| A view built from rows that change later needs a test with distinct created, updated and event times that asserts which state appears at which time | [PR 756/1][c756] | reference (testing doc candidate) |
| Test a derived per-agent state as a matrix (every run state × holding, working, idle, released, lost), with liveness first in the precedence | [PR 715/2][c715] | reference |
| `pytest -k` also filters node IDs named explicitly; a leak assertion needs a fixture name that can't occur in the fixed text | [PR 688/2–3][c688] | reference |
| A tool that checks `PATH` for another process removes what its own runner added; test it from a caller `PATH` without the executable | [PR 766/2][c766] | applied: PR #766; the rest in [#767][i767] / PR #865 |
| Investigations: own output directory per attempt; check the environment before a long run; run nested-sandbox probes on the host; detached recipe for long test files | [PR 390/1–2][c390], [PR 550/1][c550], [PR 284/5][c284], [PR 410/5][c410] | reference |
| Don't edit a checkout while a detached test run uses it | [PR 274][c274] item 1 | reference |
| To force worker loss inside `assign_task` for a mutation check, call `store._lose_agents(conn, "9999-12-31T00:00:00Z")`; a small `HubStore.sweep(...)` didn't reach loss there | [PR 918][c918] | reference |

[i3]: https://github.com/RoboNater/robomate/issues/3
[i4]: https://github.com/RoboNater/robomate/issues/4
[i81]: https://github.com/RoboNater/robomate/issues/81
[i255]: https://github.com/RoboNater/robomate/issues/255
[i275]: https://github.com/RoboNater/robomate/issues/275
[i286]: https://github.com/RoboNater/robomate/issues/286
[i296]: https://github.com/RoboNater/robomate/issues/296
[i297]: https://github.com/RoboNater/robomate/issues/297
[i346]: https://github.com/RoboNater/robomate/issues/346
[i351]: https://github.com/RoboNater/robomate/issues/351
[i381]: https://github.com/RoboNater/robomate/issues/381
[i389]: https://github.com/RoboNater/robomate/issues/389
[i408]: https://github.com/RoboNater/robomate/issues/408
[i409]: https://github.com/RoboNater/robomate/issues/409
[i417]: https://github.com/RoboNater/robomate/issues/417
[i434]: https://github.com/RoboNater/robomate/issues/434
[i461]: https://github.com/RoboNater/robomate/issues/461
[i464]: https://github.com/RoboNater/robomate/issues/464
[i467]: https://github.com/RoboNater/robomate/issues/467
[i475]: https://github.com/RoboNater/robomate/issues/475
[i478]: https://github.com/RoboNater/robomate/issues/478
[i563]: https://github.com/RoboNater/robomate/issues/563
[i564]: https://github.com/RoboNater/robomate/issues/564
[i587]: https://github.com/RoboNater/robomate/issues/587
[i588]: https://github.com/RoboNater/robomate/issues/588
[i589]: https://github.com/RoboNater/robomate/issues/589
[i590]: https://github.com/RoboNater/robomate/issues/590
[i395]: https://github.com/RoboNater/robomate/issues/395
[i668]: https://github.com/RoboNater/robomate/issues/668
[i717]: https://github.com/RoboNater/robomate/issues/717
[i751]: https://github.com/RoboNater/robomate/issues/751
[i767]: https://github.com/RoboNater/robomate/issues/767
[i774]: https://github.com/RoboNater/robomate/issues/774
[i782]: https://github.com/RoboNater/robomate/issues/782
[i885]: https://github.com/RoboNater/robomate/issues/885
[i886]: https://github.com/RoboNater/robomate/issues/886
[i887]: https://github.com/RoboNater/robomate/issues/887
[i888]: https://github.com/RoboNater/robomate/issues/888
[i889]: https://github.com/RoboNater/robomate/issues/889
[i890]: https://github.com/RoboNater/robomate/issues/890
[i891]: https://github.com/RoboNater/robomate/issues/891
[i892]: https://github.com/RoboNater/robomate/issues/892
[i897]: https://github.com/RoboNater/robomate/issues/897
[i902]: https://github.com/RoboNater/robomate/issues/902
[i898]: https://github.com/RoboNater/robomate/issues/898
[i899]: https://github.com/RoboNater/robomate/issues/899
[i900]: https://github.com/RoboNater/robomate/issues/900
[i937]: https://github.com/RoboNater/robomate/issues/937
[i943]: https://github.com/RoboNater/robomate/issues/943
[i945]: https://github.com/RoboNater/robomate/issues/945
[e286]: https://github.com/RoboNater/robomate/issues/286#issuecomment-7012046991
[e564]: https://github.com/RoboNater/robomate/issues/564#issuecomment-7012047562
[e589]: https://github.com/RoboNater/robomate/issues/589#issuecomment-7089078777
[e886]: https://github.com/RoboNater/robomate/issues/886#issuecomment-7541177290
[e892]: https://github.com/RoboNater/robomate/issues/892#issuecomment-7541177546
[i592]: https://github.com/RoboNater/robomate/issues/592
[i600]: https://github.com/RoboNater/robomate/issues/600
[i737]: https://github.com/RoboNater/robomate/issues/737
[i783]: https://github.com/RoboNater/robomate/issues/783
[i849]: https://github.com/RoboNater/robomate/issues/849
[i851]: https://github.com/RoboNater/robomate/issues/851
[i852]: https://github.com/RoboNater/robomate/issues/852
[c3body]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7015867200
[c586]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7015950995
[c586r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7015950470
[c78]: https://github.com/RoboNater/robomate/issues/3#issuecomment-5944704905
[c86]: https://github.com/RoboNater/robomate/issues/3#issuecomment-5953239222
[c89]: https://github.com/RoboNater/robomate/issues/3#issuecomment-5957589613
[c237]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6215958781
[c236]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6219291947
[c259]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6232967261
[c266]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6240941833
[c274]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6244924962
[c283]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6252351236
[c284]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6252409775
[c294]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6271476494
[c306]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6289720171
[c344]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6377536973
[c345]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6377699100
[c348]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6383064684
[c379]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6404615353
[c390]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6478649985
[c405]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6528493291
[c406]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6534528761
[c410]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6561461391
[c419]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6562685905
[c432]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6588700041
[c449]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6724738999
[c457]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6742858910
[c459]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6747467167
[c463]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6757201027
[c466]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6769251516
[c472]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6784193491
[c476]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6785542569
[c474]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6795005746
[c484]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6823649701
[c494]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6853390713
[c521]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6882599341
[c535]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6901235492
[c539]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6902374049
[c550]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6906662167
[c560]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6947022875
[c570]: https://github.com/RoboNater/robomate/issues/3#issuecomment-6979018263
[c584]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7007607349
[c784]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7287017185
[c789]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7292063576
[c789r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7292225859
[c792]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7299235874
[c793r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7311715924
[c793]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7311716414
[c806]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7334376272
[c816]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7367989432
[c815]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7430387044
[c476r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7430387467
[c821]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7430387995
[c823]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7430388409
[c824]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7430388768
[c830]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7457956837
[c833]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7457957138
[c839]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7457957436
[c840]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7457957694
[c844]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7457958090
[c845]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7457958500
[c846]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7457958809
[c830d]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7457959125
[c847]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7457959623
[c630]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7079436456
[c641p]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7086226457
[c641]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7089078596
[c667]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7114857325
[c670]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7120451815
[c688]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7150990161
[c715]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7192946629
[c716]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7194637903
[c728]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7210637363
[c738]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7226617451
[c749]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7239198388
[c756]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7244409030
[c755]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7249958984
[c760]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7250425180
[c763]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7250745365
[c766]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7257545128
[c765r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7257689971
[c765]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7257690282
[c768r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7259014744
[c768s]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7259015045
[c768]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7259015380
[c773r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7259783146
[c773]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7259783418
[c778]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7264249962
[c780]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7267484725
[c788]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7288651578
[c864]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554722475
[c872]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554723107
[c873]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554723867
[c874]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554724699
[c875]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554725316
[c884]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554726007
[c896]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554726659
[c917]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628456316
[c918]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628456756
[c919]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628457197
[c919r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628457646
[c920]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628458091
[c922]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628458616
[c925]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628459551
[c925p]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628460108
[c928]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628460625
[c930]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628461154
[c931]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628461649
[c932]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628462176
[c932r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628462717
[c933]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628463260
[c934]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628463830
[c934m]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628464402
[c935]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628464963
[c935r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7628465542
[triage-20261208_3c0871aa]: https://github.com/RoboNater/robomate/pull/884
[triage-20261209_c8ee6cdf]: https://github.com/RoboNater/robomate/pull/896
[triage-20261211_7f3dc52f]: https://github.com/RoboNater/robomate/pull/947
