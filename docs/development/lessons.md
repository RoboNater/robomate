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

- 2026-12-30 · run `20261230_61480367` · [triage PR][triage-20261230_61480367] · newest 25 visible (11 unprocessed left), widened by 0 ·
  covered 7901825592, 7901825880, 7901826195, 7901826484, 7901826780, 7901827092,
  7901827394, 7901827709, 7901827952, 7901828261, 7901828533 · 0 visible left
- 2026-12-30 · run `20261230_9541c050` · [triage PR][triage-20261230_9541c050] · newest 25 visible, widened by 0 ·
  covered 7901828829, 7901829109, 7901829418, 7901829681, 8050241107, 8050241593,
  8050242053, 8050242519, 8050243026, 8050243503, 8050244058, 8050244576, 8050245134,
  8050245634, 8050246145, 8050246676, 8050247168, 8050247645, 8050248167, 8050248639,
  8050249113, 8050249611, 8050250079, 8050250592, 8050251084 · 11 visible left
- 2026-12-19 · run `20261219_b896b45d` · [triage PR][triage-20261219_b896b45d] · newest 25 visible (19 unprocessed left), widened by 0 ·
  covered 7031176139, 7031176423, 7038902412, 7041507769, 7041906990, 7045356085,
  7054855879, 7062682994, 7062760155, 7062901833, 7079821818, 7080346536, 7550570744,
  7554715987, 7554716602, 7554717260, 7554718142, 7554718929, 7554719604 · 0 visible left
- 2026-12-19 · run `20261219_409ec7b3` · [triage PR][triage-20261219_409ec7b3] · newest 25 visible, widened by 0 ·
  covered 7554720378, 7554721067, 7857231397, 7857231832, 7857232261, 7857232669,
  7857233076, 7857233477, 7857233920, 7857234285, 7857234638, 7857235005, 7857235377,
  7857235727, 7857236090, 7857236494, 7857236877, 7857237238, 7857237621, 7857238001,
  7857238386, 7857238821, 7857239224, 7857239637, 7857240059 · 19 visible left
- 2026-12-19 · run `20261219_954c04a5` · [triage PR][triage-20261219_954c04a5] · newest 25 visible, widened by
  1 (7554721728: batch comment 7859363283 item 2 cites it as related) ·
  covered 7554721728, 7857240451, 7857240820, 7857241159, 7857241573, 7857241964,
  7859361766, 7859361960, 7859362166, 7859362404, 7859362625, 7859362917, 7859363283,
  7859363704, 7859363942, 7859364211, 7859364490, 7859364801, 7859365055, 7859365312,
  7859365786, 7859366248, 7859366544, 7859366750, 7859366974, 7859367195 · 44 visible left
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
| Read every full SHA in evidence back from the forge | [#3 body/1][c3body] | [PR 463 trailer][c463] (remedy available: lesson only); [PR 884][c884] (the typed result's commit field held an invented expansion of a short SHA; remedy available: shipped in the guides, not followed); [PR 994][c994] (a short SHA in `submit_result` `commits.0` was rejected immediately by the `^[0-9a-fA-F]{40}$` schema pattern in `agent_hub_common.models` and fixed before review; remedy available: shipped schema check) | applied: `guides/implementer.md`, `guides/reviewer.md` require the full verified SHA, `ImplementerResult` enforces `^[0-9a-fA-F]{40}$` (`models.py`) against short SHAs, and [#949][i949] / PR #1134 (bridge verifies 40-char SHAs exist and are pushed) |
| Before reporting a PR head, confirm every working-tree fix is in the pushed commit (`git status` clean, `git diff origin/<branch>` empty); otherwise the PR's claims describe code the reviewer can't see | [PR 925][c925] | — | applied: [#949][i949] / PR #1134 |
| Run documented and acceptance commands live; tests that grep for fragments of a command, or call it in-process, are not enough | [#3 body/2][c3body], [PR 259/1–2][c259] | [PR 602/1][c602] (GitLab appendices prescribed invalid `-F <field>@<file>` while prose-fragment tests passed; caught in `r1-1` and verified live on #69; remedy available: AGENTS.md); [PR 919][c919r] (an audit script embedded in an investigation doc counted nothing against real telemetry, then missed the `sessions/*-bridge.jsonl` layout; remedy available: AGENTS.md; two review rounds); [PR 917][c917] *related* (a plan's cited columns, streams, state rules and commands are checked against the source, and each acceptance bar names the step that builds its measuring tool); [PR 989, 991/1][c989] *related* (run CLI-printed recovery/fix commands verbatim in every supported config scope and layer and verify retrying the original command succeeds; when preserving a setting, name both setting and defining file and test lower-priority precedence); [PR 1054/1][c1054] (a draft proposal quoted 2 timing-search hits where its own acceptance command returned 10 on `origin/main`, costing a changes-requested round; remedy available: AGENTS.md) | applied: `guides/implementer.md`, `guides/reviewer.md`, AGENTS.md ("run every script and entry point") |
| Report a smoke run or check that didn't run as not done; quote its real output | [PR 259/1][c259] | [PR 294/4][c294] (remedy available: lesson only); [PR 985][c985] *related* (published regression/mutation table kept an earlier SHA and stale `1815 s` diagnostic after a follow-up changed the checked value to `1800 s`; caught in round-2 review after [#898][i898] / PR #957 shipped) | tracked: [#286][i286] (run-record drift); pilot proposed in [#286 comment][e286]: record tested commit, platform and outcome in the PR record |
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
| Mark an acceptance item met only on evidence checked at that head: a way the change could break a stated rule is reproduced, ruled out or reported as a finding ("minor" decides blocking, not reporting); a retired file the issue names is read at its last version before accepting that a replacement covers it | [PR 756/2][c756], [PR 780/2][c780] | [PR 985][c985] *related* (refresh mutation table's SHA and expected output together when a follow-up changes an assertion or diagnostic; caught in round-2 review) | applied: [#898][i898] / PR #957 (`guides/reviewer.md`) |
| Reread a reworded sentence in its final form for meaning: a word-ban search can pass while the text implies the wrong actor (never qualify a negated rule by role), and a softened claim must keep the measured value its record gives | [PR 641/1][c641] | [PR 773/2][c773] *related* (a reworded evidence sentence misstated the measured value) | reference: each found in review at one round; nothing reached `main` |
| When a change or refactor must preserve existing behaviour or leave the default path unchanged, compare base and head side by side across each input or environment combination (varying guards independently) and add a regression test for any unintended difference | [PR 778][c778] | [PR 934][c934] *related* (routing more cases into a stricter refusal path turned `stop` on a fully exited group from exit 0 into exit 4; a scratch probe against base found it as a blocking finding); [PR 983][c983] *related* (extracting a shared helper regressed a known-mode below-profile warning despite green unit tests until review compared base and head across 9,261 combinations) | reference: each found in review at one round; nothing reached `main` |
| Build the 250 ms latency-run list from `git diff --name-only` against the base, and finish those runs before posting the review | [PR 768/1][c768] | [PR 1003/2][c1003] *related* (run `ROBOMATE_TEST_DB_LATENCY_MS=250` passes by themselves on native Windows rather than concurrently with other pytest/mypy jobs, which pushed 3-cycle certification tests past `LIVENESS_S`) | reference: cheaper to repeat than to carry (an edited review comment); native Windows certifier timeout flake applied: [#1048][i1048] / PR #1109 |
| Privacy-scrub evidence drafts — including RFC 4193 (`fd7a:`) and link-local (`fe80:`) IPv6 literals, hostnames, usernames, home paths and token prefixes — before opening even a draft PR; closed draft PR diffs (`refs/pull/<n>/head`) and remote branches stay public on GitHub | [PR 978][c978], [PR 978 batch/2][c978b] *same incident* | — (Draft PR #973 exposed a host IPv6 address and required operator-run cleanup [#979][i979]) | tracked: [#1050][i1050] |
| Write each evidence capture or investigation attempt to its own file or output directory rather than overwriting | [PR 390/1–2][c390] | [PR 1023][c1023] (an overwritten post-wizard capture hid a Defender status gap in `r1-1`; remedy available: lesson only); [PR 1021/3][c1017] *related* (redirect each rerun's output share to a fresh folder) | reference: caught in review before merge; no mechanical check distinguishes intentional from accidental overwrites |
| Run user-facing cleanup and undo snippets verbatim against adjacent marker files, and limit deletions to named files — never recursively delete shared directories (`%LOCALAPPDATA%\robomate` holds `hubs.json` and credentials; `%APPDATA%\uv\python` can hold unrelated Pythons when `UV_PYTHON_INSTALL_DIR` is overridden) | [PR 1023][c1023] | — (caught in PR #1023 `r2-1` and self-found before merge) | reference: applied in PR #1023; rare/circumstantial (one doc's undo block; no `Remove-Item -Recurse` remains in `docs/`) |
| Verify hand-copied SHA-256 digests before committing as a pin: check length is 64 hex chars and compare against a fresh `sha256sum`/`Get-FileHash` of both downloaded and staged copies | [PR 1017/1][c1017] | — (PR #1017 `r1-1` caught a 63-char hash) | reference: ordinary competence; caught in round-1 review |
| Validate commit-pinned same-repository links and `#heading` fragments in post-merge comment templates; `tests/test_doc_links.py` checks relative links only | [PR 1030][c1030] | — | reference: rare/circumstantial (no broken anchor occurred; extending `tests/test_doc_links.py` is tracked post-MVP in [#700][i700]) |
| Verify forge-state claims (remote branch existence, follow-up issue status, PR state) live against the forge before writing a closeout report or disposition rather than relying on a remembered guide rule or earlier state | [PR 955][c955c] | [PR 959][c959c] (bob's closeout report claimed [#960][i960] was still unfiled 9 minutes after charlie had created it; remedy available in part: PR #959 updated `guides/worker.md` for change-request state only) | applied: [#1037][i1037] / PR #1136 (run-report forge-state verification, including [#1037 comment][e1037] for follow-up issue claims); false-contradiction follow-up tracked in [#1155][i1155] |
| Check a per-component behaviour claim (such as an agent launcher's failure mode) against the enclosing supervisor level the operator actually sees (`start-run`) and document both levels | [PR 599/3][c599] | — | reference: ordinary competence; applied in PR #599, caught in round-1 review |
| Before reproducing or blaming code for an older flake issue, compare its quoted lines against current `origin/main` (`git log <issue-commit>..origin/main -- <file>`) to confirm a later commit hasn't already fixed the suspected cause | [PR 607/2][c607] | — | reference: ordinary competence; rare/circumstantial |
| To verify independently that a shared issue-body edit changed only the anchored text, diff the last two revisions from GraphQL `userContentEdits` | [PR 857][c857] | — (related to [#3 body/3][c3body]) | reference: verification technique (`dev/edit-shared-body.py` checks anchored diffs on the implementer side) |
| Check a precedent cited in a triage or owner comment against the code before repeating it | [PR 1133][c1133] | — (`#936`'s comments said the doctor already set `allowUnsandboxedCommands=false`, but it passes no sandbox settings at all; caught in round-1 review `r1-1`; related ledger 404 wording fixed in PR #1163) | reference: ordinary competence; doctor sandbox policy tracked in [#1164][i1164] |
| Telemetry for a tool call must include the processing that produces its result (put rendering and validation inside the observed call so post-processing failures aren't recorded as `phase: success`) | [PR 1119][c1119] | — (caught in round-1 review `r1-1`) | reference: applied in PR #1119; ordinary competence |
| Before adding a stop to a retry loop, find out what the retries are for: read the issue that introduced the retried behaviour and test its original case so a crash-loop cap doesn't break intended backoff | [PR 1148/1][c1148] | — (crash-loop cap stopped `#158`'s usage-limit backoff; missed in issue, implementation and review, caught by operator) | tracked: [#1160][i1160] (regression fix), [#1171][i1171] (guides rule) |
| Step 1's queue scan for cross-references must recognise bare-comment citations (such as `#3 comment <id>`) as well as full `issuecomment-<id>` URLs | [PR 1049/2][c1049] | — | tracked: [#895][i895] ([#895 comment][e895]) |
| When rebuilding the `#3` triage queue during review, read the pre-triage base (`origin/main`) ledger rather than the PR head's ledger, which marks the batch it just recorded as `COVERED-NOT-HIDDEN` | [PR 1052/2][c1052] | — | tracked: [#895][i895] ([triage PR][triage-20261230_61480367] P3 comment) |
| A branch-absence check must see the branch-specific HTTP 404 (`Branch not found`) after a same-credentials known-good branch read succeeds (see the sandbox HTTPS row below): discarding output (`gh api … >/dev/null 2>&1`) and reading a non-zero exit proves only a failed lookup, not deletion; keep stderr or check the status | [PR 1081][c1081] | — (bob's `CloseoutResult` did this) | tracked: [#1093][i1093] |

## Tests that can fail

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Show a regression test fails without the fix, in a checkout like CI's, on the test's own behavioural assertion: restore every file the tests depend on, and keep new names and test-facing signatures while reverting only the behaviour | [PR 266][c266] item 3, [PR 306/2][c306] | [PR 379/1][c379], [PR 466/1][c466] (no remedy until #467); [PR 457/2][c457] *related*; [PR 612][c612] (reverting all of `scripts/denise.py` hit a `TypeError` on a new signature; patching out only the guard failed on the behaviour; predated [#892][i892] / PR #968); [PR 789][c789r] (rename), [PR 792/3][c792] (signature), [PR 830][c830] (half-restored checkout), [PR 688/1][c688] (a name the fix added and a test monkeypatches; `AttributeError` at setup) *related* (remedy available: the guides' "own assertion" clause caught each, at one extra mutation run) | applied: [#467][i467] / PR #484 (generic rule in `guides/reviewer.md` and `guides/implementer.md`; concrete copy recipe in [`regression-check.md`](regression-check.md)); [#892][i892] / PR #968 (minimal-mutation recipe in `regression-check.md`) |
| A condition wait that is already true makes the test vacuous; run a test with its feature off | [PR 379/2][c379], [PR 432/7][c432] | — | applied: [#381][i381] (`testing-time-and-waits.md`) |
| Give each negative case input that breaks only the rule under test; with overlapping safeguards, neutralize the fallback to isolate the layer a test claims to cover | [PR 494/2][c494], [PR 521/4][c521] | — (both found by the #467 check working in review); [PR 765][c765r] (one exit code for every fake call hid a dropped check; remedy available: shipped in `guides/reviewer.md` step 4, which caught it in review after the implementer's first head missed it); [PR 1145/1][c1145] *related* (using only exit codes `0` and `1` hid boolean reduction of the exit code until a distinctive code `23` caught it; remedy available: shipped, caught in review) | applied: [#588][i588] (`guides/reviewer.md` step 4; repair checklist in `testing-time-and-waits.md`) |
| Prove a nested pytest inherited the warning policy by injecting a warning | [PR 466/4][c466] | — | reference ([`testing-patterns.md` §3](testing-patterns.md#3-nested-pytest), [#589][i589]) |
| A test message that avoids the old wording proves type-based detection | [PR 274][c274] item 2 | — | reference |
| A test that checks a document for required or forbidden text must search only the section that carries the requirement, anchored so it fails if the section moves, while guide-wide prohibitions keep searching the full served guide. Prove it by mutation: required text placed only outside the section must fail; section-scoped forbidden text inside the section must fail and outside it must pass; guide-wide forbidden text must fail in any section | [PR 586/1][c586] | [PR 788/1][c788] (a rule stated twice: restoring the base file failed, deleting one copy didn't; remedy available: lesson only); [PR 959][c959] *related* (anchoring guide regression tests on fix-introduced wording caused `IndexError` on base revert instead of assertion failure; anchor on base-branch headings/text; predated [#888][i888] / PR #988 and [#892][i892] / PR #968); [PR 982][c982r] (whole-guide pins passed after changing initial REVIEW because the RE-REVIEW copy kept the ban; caught in round-1 review `r1-2`; predated [#888][i888] / PR #988's shared `section()` helper); [PR 988/1][c988] *related* (migrating guide pins to `section()` reused a section-scoped `text` variable and narrowed two whole-guide prohibitions in `tests/test_guides.py`, reaching `main`) | applied: [#888][i888] / PR #988 (`tests/doc_sections.py` `section()`, [`testing-patterns.md` §6](testing-patterns.md#6-document-pins)); tracked: [#1040][i1040] (restore the two narrowed prohibitions in `tests/test_guides.py`, plus [#1040 comment][e1040] to clarify `testing-patterns.md` §6) |
| A new launcher preflight needs a stub in every subprocess test; don't re-root fixtures to dodge a host-path check (a sandbox's `/tmp` can exist and be read-only), and leave the real check to one test that probes and skips with a reason | [PR 550/2][c550] | [PR 793][c793r] (remedy available: shipped in [`testing-patterns.md` §2](testing-patterns.md#2-testing-the-real-child-environment), [#589][i589], not followed; green CI missed a read-only `/tmp`); [PR 773/1][c773] *related* (a stub of a widened call must record and assert the new argument; found by the reviewer's mutation check); [PR 858/2][c858] *related* (adding a startup forge read without stubbing it in existing startup tests let a warn-and-continue fallback keep unrelated tests green while calling real `gh`; caught in round-1 review; remedy available: `testing-patterns.md` §2); [PR 984][c984t] *related* (a pre-launch fake must record arguments and environment and answer only for the isolated profile; `r1-3` passed with `--standalone` removed or ambient env inherited) | reference ([`testing-patterns.md` §2](testing-patterns.md#2-testing-the-real-child-environment)); applied: [#889][i889] / PR #928 (`tests/test_test_hygiene.py` fails on a hard-coded `/tmp` root, and conftest's `short_lane_tmp` is the one probe); [#891][i891] / PR #967 (`testing-patterns.md` §2) |
| Set up test state through the path production takes, and leave unset in the test what production may leave unset: a store shortcut or a pinned identity variable supplies what the real path is responsible for | [PR 806/1][c806] | [PR 1105/2][c1105] (a hand-written marker in pytest's `0o700` temp directory was unreadable without elevation where production's `create_pending` grants access; remedy available: shipped in [#891][i891] / PR #967; caught by Windows CI) | applied: [#891][i891] / PR #967 ([`testing-patterns.md` §2](testing-patterns.md#2-testing-the-real-child-environment), `guides/reviewer.md`) |
| Reverting the whole fix isn't enough: mutate each part on its own (each check in a fix's condition, each change of a multi-change fix, each member of a set a test claims to cover), and report the matrix. Give fixtures inputs that reach each check, assert every expected member by name, mutate fakes as well as production code, and write no assertion that cannot fail | [PR 630][c630], [PR 716/2][c716], [PR 738/1][c738] | [PR 768][c768s] *related* (the assertion accepted any one member; the behaviour to remove was in the fake; remedy available in part: #588's reviewer mutation check found it); [PR 980][c980] *related* (`r1-2`: refusal message printed issue numbers in both a naming clause and a trailing summary list, so a bare substring assertion survived removing one name; assert against the specific naming clause; remedy available: `guides/reviewer.md` mutation check caught it); [PR 984][c984t] *related* (`r1-3` fake ignored `--standalone` and ambient env; caught in round-1 review); [PR 1013, 1031/2][c1013] (PR #1013 `r1-2` missed the cleanup path clearing pending replacement on task finish; PR #1031 `r1-1`/`r2-1` fixtures always built the normal layout so the token-directory guard was never reached; remedy available: shipped in [#892][i892] / PR #968, whose reviewer mutation check caught both before merge); [PR 1076/1][c1076] (bob removed `pr_url is None` and `approved_sha is None` in one edit and claimed coverage of an untested guard; nudge ordering also survived; reviewer's per-part mutations caught both in `r1-1`/`r1-2`; remedy available: shipped in [#892][i892] / PR #968); [PR 1077/2][c1077] *related* (charlie's 22-mutation check found two guards bob's 5-row table missed — statement hash and linked sidecar — fixed before merge; remedy available: shipped in [#892][i892] / PR #968); [PR 1085/1][c1085] *related* (`r1-1` checked workflow-ID cache only through a stub/single run so removing cache-clearing went unnoticed; `r1-3` had fallback cases that couldn't fail; caught in round 1); [PR 1087/3][c1087] *related* (per-part mutation found untested guard and deadline branches, pinned in r2); [PR 1129/2][c1129] *related* (explicitly passing `0` doesn't pin a default of `0`; omit the flag and mutate the default; caught in round 1); [PR 1135/2][c1135] *related* (mutate one alternative in a joined regex with `(?!)` rather than deleting it, which can leave an empty alternative matching everything); [PR 1145/2][c1145] *related* (only `step_finish` of five lifecycle types was pinned; gap logged on [#4][i4]); [PR 1148/3][c1148] *related* (consecutive-failure counter reset was never reached by all-clean/all-progress/all-failing sequences; test partial streak + reset + more failures; caught in round 1); [PR 1152/2][c1152] *related* (redemption checks were tested but session limits after redemption weren't; reviewer disabled them and tests passed; caught in round 1) | applied: [#892][i892] / PR #968 (`guides/implementer.md`, `guides/reviewer.md`, [`regression-check.md`](regression-check.md)) |
| A fake for an external tool, or a fixture for its configuration, encodes the author's assumption: run the code once against the real tool for each distinct query or configuration layer, in a disposable home | [PR 765/1][c765], [PR 766/1][c766] | earlier, as techniques: [PR 419][c419], [PR 521/3][c521] *related*; [PR 922][c922] (PR #845's log-viewer fixture assumed a failed Codex MCP call fills `error.message`; real events carry `error: null` and the reason in `result.content`, so the viewer showed no reason on `main` until #904; the fixture predates this row; PR #922 mirrors captured events) | reference: each found in review at part of one round; the earlier rows were techniques only. PR 922's merged defect stays reference: #904 / PR #922 fixed it from captured events, no cheap check tells a hand-written fixture from a captured one, and a guide rule costs context on every run for one merged defect |
| Test parser helpers against the format's full grammar, not only shapes present in today's files | [PR 988/3][c988] | — (`section()` missed bare `##`, fence closers with suffix text and backticks in info strings, costing two review rounds) | reference: ordinary competence; applied in PR #988 |
| When a PR adds or changes rules in a served guide, assert every new sentence and any prescribed command or flag syntax literally against `guide_response` for each role and forge, not only most sentences or surrounding prose | [PR 598/2][c598], [PR 602/1][c602] | — | reference: ordinary competence; caught in round-1 review in both PRs (multi-change mutation covered by [#892][i892] / PR #968) |
| Count, don't time — never put a real-time upper bound on a test: neither an `elapsed < N` assertion (assert the resulting inbox and workflow state instead) nor a shortened hub-enforced deadline before an asserted startup stage (use a `LIVENESS_S`-scaled margin or a condition wait) | [PR 613/2][c613], [PR 614][c614] | — (both recurred after [`testing-time-and-waits.md`](testing-time-and-waits.md#the-rules) rule 5 "Count, don't time" and "No `elapsed < N` as a fast-fail" shipped, and both passed the 250 ms probe; caught in round-1 review) | applied in part: [`testing-time-and-waits.md`](testing-time-and-waits.md#the-rules) rule 5; tracked: [#733][i733] ([triage PR][triage-20261219_b896b45d] P1 comment extending the `tests/` sweep, AST check and subprocess-hub note) |
| A static check that requires a safe keyword must not accept another keyword whose effect depends on its runtime value (e.g. `run(input=None)` still inherits stdin and `check_call(input=...)` raises `TypeError`); put legitimate exceptions on a short, named exemption list | [PR 1120/1][c1120] | — (caught in round-1 review `r1-1`) | reference: applied in PR #1120; ordinary competence |
| Tie each text-matched claim to its exact subject and its own sentence; include other-subject, negated, uncertain and real-report sentences (and dotted names like `release/v1.2`) in the first test set (related to [PR 494/2][c494]) | [PR 1136][c1136] | — (3 review rounds, 10 blocking findings; `"no longer exists on origin"` still slipped through to `main`) | tracked: [#1155][i1155] (merged false-contradiction fix; [#1155 comment][e1155] adding a real-report sentence test set) |
| Key static-check exemption lists (such as `STDIN_EXEMPTIONS` in `tests/test_test_hygiene.py`) by enclosing function name rather than line number, so unrelated edits above an exempt call do not break the hygiene test | [PR 1147][c1147] | — (`cli.py:2540` shifted to `2572` in PR #1147 and `2588` by current `main`) | tracked: [#1173][i1173] |

## Search for copies and consumers

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| When a shared rule, instruction, name, field, query or validator changes, search for its copies and trace its callers and readers of persisted data; when a check covers a set (for example every place that sets an environment variable), find its producers by searching, not from a hand-kept list; report out-of-scope instances separately | [#3 body/5][c3body], [PR 306/1][c306] | [PR 410/1][c410], [PR 449/2][c449], [PR 560/2][c560] (lesson only); [PR 586][c586r] (producers of a set; no remedy until [#600][i600]; found in review, reported as [#592][i592]); [PR 283/1][c283], [PR 284/4][c284], [PR 494/1][c494], [PR 474/1][c474] *related*; [PR 629][c629r] (adding `get_role_guide` for the orchestrator updated `create_worker_mcp` but missed `ALICE_TOOLS`, `create_orchestrator_mcp` and `worker_mcp/main.py`'s accounting set; caught in `r1-1`/`r1-4`; remedy available: AGENTS.md; `ALICE_TOOLS` and `prepare-run.py` later retired in PR #749); [PR 839][c839] *related* (inverse operation; row below); [PR 763/1][c763] (a shared helper's new early return; remedy available: AGENTS.md), [PR 773][c773r] (a hit set aside as historical was a live procedure and reached `main`; the set's other members were untested; remedy available), [PR 780/1][c780] (a copy that calls itself verbatim was left unchanged; remedy available; [#782][i782] / PR #820 now tests that block); [PR 760/1][c760] *related* (a new combination of states; an unchanged shared lookup returned the wrong row); [PR 859][c859] *related* (changing `release_agent` to cancel open tasks missed its MCP tool docstring — the only tool description Alice sees — caught in `r1-1`; remedy available: AGENTS.md copy rule); [PR 861][c861] *related* (a value checked, created and used in three places was duplicated by construction in `prepare_lane_tmp` instead of calling one shared builder `lane_tmp_path`; bob's mutation check caught it before review; remedy available in part: AGENTS.md copy rule); [PR 874/1][c874] (four copies of rewritten hub messages left unchanged; the reviewer found them by searching for the phrases, and the fix moved them into shared constants; remedy available), [PR 933][c933] (prose in `agent-recovery.md` describing the changed sandbox grants; remedy available; the comment proposed broadening the deleted-file row instead); [PR 947][c947s] *related* (a proposal's evidence scan omitted `packages/cli` from its declared `packages/*/src` scope, reporting 13 subprocess calls / 0 missing `stdin` instead of 19 / 2; caught in round-1 review before closeout filed [#950][i950]; remedy available: AGENTS.md search-for-producers rule); [PR 948][c948c] *related* (making the unreadable-remote-ref fallback non-fatal updated the worktree loop but missed the branch loop; caught in round-2 review `r2-1`; remedy available: AGENTS.md copy/caller rule); [PR 959][c959c] (updating the closeout rule in served guides missed the hub's runtime closeout request string, filed as [#960][i960]; remedy available: AGENTS.md copy rule); [PR 961][c961] *related* (a new link rule omitted what to link before the target record exists and didn't carry a FOLLOW-UP fallback into implementer/reviewer steps; caught in round-1 review `r1-1`/`r1-2`; worker-guide copy tracked in [#1036][i1036]; remedy available: AGENTS.md copy rule); [PR 968][c968] *related* (changing a procedure's preferred mutation method left the adjacent runnable scratch-copy example unconditionally restoring the base file; caught in round-1 review `r1-1`; remedy available: AGENTS.md copy rule); [PR 988/2][c988] (first inventory covered only pins already in hand; `r1-1` found more; remedy available: [#588][i588]/[#600][i600]); [PR 1110][c1110] *related* (when leaving a search hit unchanged with a reason, judge the prompt by when the harness shows it: MCP server `instructions` appear before `join`, not after; caught in round 1 `r1-1`); [PR 1120/2][c1120] *related* (issue said 19 subprocess calls, current tree had 24; two newer callers received explicit decisions; remedy available and followed) | applied: [#588][i588] (AGENTS.md "Changing things"; a reviewer groups instances of one defect into one finding), [#600][i600] (AGENTS.md builds a checked set by searching for its producers; `guides/reviewer.md` re-runs the search), and [#886][i886] / PR #958 (list each search hit left unchanged, with its reason, in `guides/implementer.md` and `guides/reviewer.md`) |
| A new branch or inverse operation of a shared tool (uninstall, remove, a role-specific branch) must apply the original's guards, wrappers and identity updates: compare it with the original side by side, and test it with two consumers of the shared resource | [PR 839][c839], [PR 806/1][c806] (new branch skipped the telemetry wrapper) | [PR 951][c951g] *related* (temp-area cleanup ran before `clean_worktrees` and could delete a recorded registered git worktree, bypassing `clean_worktrees` and `--safe` guards; caught in round-2 review `r2-1`; predated [#891][i891] / PR #967) | applied: [#891][i891] / PR #967 (`guides/reviewer.md`) |
| Treat a deleted or retired file or command as a shared name: grep for every deleted name (error messages, docstrings, install text), not only the issue's alias pattern; an issue that names files checks they still exist at the base | [PR 749/1][c749] | [PR 788/2][c788] *related* (the issue side; cost nothing) | tracked: [#899][i899] (P3 of [PR #896][triage-20261209_c8ee6cdf]) |
| A new assignment field must be tested all the way to the worker | [PR 348/1][c348] | — | applied: [#351][i351] |
| Check a roadmap decision against every place #2 names the issue | [PR 405][c405] item 2 | [PR 406][c406] (same day; lesson not yet posted) | retired: [#408][i408] removed roadmap edits from ordinary runs |

## Windows and cross-platform

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Generated and byte-compared files need `eol=lf`, and checks should normalize line endings on every input | [PR 584][c584] | earlier: `guides/**`, two [#4][i4] items; [PR 86/1][c86], [PR 86/3][c86], [PR 89/7][c89] *related* | applied: [#587][i587] (`sync-worker-prompt.py` later retired in PR #749); [#590][i590] / PR #999 adopted repository-wide LF with CRLF for Windows batch scripts (`.gitattributes`, `tests/test_line_endings.py`). Native Windows: fresh clone 449 → 0 CRLF working copies; existing checkout 449 → 448 after switching, clean status. Use an ordinary pull; for an all-LF checkout, use a fresh clone, never a forced rewrite. |
| On Windows, a venv `python.exe` starts the real interpreter as a child, so the recorded PID isn't `Popen.pid` | [PR 86/2][c86] (second, after #40 / PR #57) | [PR 476/1][c476] (remedy available: lesson only); [PR 599/1][c599] (unchanged `tests/test_agent_launcher.py` `test_stop_terminates_an_orphaned_harness_and_records_its_exit` launched `sys.executable` on Windows, recording the trampoline PID so the real child survived; fixed by launching `sys.base_prefix/python.exe` and asserting the child's self-reported PID; remedy available: lesson only, predated [#589][i589] and [#601][i601] / PR #862) | applied in part: [#601][i601] / PR #862 (process-tree stop on Windows); reference ([`testing-patterns.md` §1](testing-patterns.md#1-windows-process-identity-and-liveness), [#589][i589]) |
| `os.kill(pid, 0)` sends Ctrl-C on Windows; use `process_alive` | [PR 472/3][c472] | — | applied ([`testing-patterns.md` §1](testing-patterns.md#1-windows-process-identity-and-liveness), [#589][i589]): native probe in `agent_hub_common.registry` and `tests/fake_harness.py`; launcher tests assert the Windows path never sends signal 0 |
| Isolate both user config directories in tests; run platform-branched paths on both platforms | [PR 284/1][c284] | [PR 925][c925p] *related* (simplifying a helper dropped its Windows Git Bash branch; found at the first review) | applied: conftest `isolated_machine_state` |
| Name the platform a local test count comes from; local counts can't speak for skipped platform cases | [PR 284/1][c284] | [PR 344/6][c344] (lesson only); [PR 928][c928] *related* (adopting a shared skip-capable fixture moved a test from running on Windows to skipping there; the review saw the skip and accepted it, and the loss reached `main`) | applied in part: [#890][i890] / PR #966 (`ci-windows-step-logs.md` §4 compares a changed test's Windows skip with base); tracked: [#286 pilot][e286] records platform, [#943][i943] restores the lost test |
| Approve Windows-only code only after Windows CI or native evidence on that head | [PR 476/5][c476] | [PR 840/2][c840] *related* (Alice's assignment said not to wait; the reviewer followed the guide and waited) | applied: [#588][i588] (`guides/reviewer.md` approval decision; materiality criteria in [`AGENTS.md`](../../AGENTS.md) Validation); orchestrator side: PR #848 ([#737][i737]) forbade only a non-material declaration, and [#900][i900] / PR #982 now forbids a materiality statement or hint in either direction and a CI-wait instruction, with a hub warning when a review assignment repeats one |
| Text printed from served guides needs console-encoding coverage (cp1252) | [#3 body/6][c3body] | [#589 comment (PR 641)][e589]; [PR 792/4][c792] *related* (`python -S`, not `-I`, keeps `PYTHONIOENCODING`) | applied: [#890][i890] / PR #966 ([`testing-patterns.md` §4](testing-patterns.md#4-windows-text-decoding-cp1252), the `-S` note); reference ([`testing-patterns.md` §4](testing-patterns.md#4-windows-text-decoding-cp1252), [#589][i589]) |
| `mypy --platform` reproduces a platform-only failure | [PR 86/6][c86] | [PR 89/3][c89] *same day, related*; [PR 934][c934m] *related* (`pytest.mark.skipif` doesn't narrow types for Windows `mypy`; put the OS guard in the test body); [PR 1087/1][c1087] (a Linux-only `pytest.mark.skipif` didn't hide `os.getsid` from `mypy --platform win32`; remedy available: lesson only; native Windows CI caught it) | tracked: [#1172][i1172] |
| Windows tests that fake Linux by overriding `sys.platform` reach Linux-only kernel calls unless production code also guards with `os.name == "posix"` | [PR 1087/1][c1087] | — (caught by native Windows CI) | reference: loud and self-correcting; applied in PR #1087 |
| Don't monkeypatch `os.name` on Windows Python 3.12 | [PR 86/4][c86] | [PR 1077/3][c1077] *related* (use `sys.platform == "win32"` for Windows guards so tests can monkeypatch the platform without breaking `pathlib`) | reference (testing doc candidate) |
| Git for Windows `bin/bash.exe` is a forwarding launcher; log argv at every hop; PowerShell treats typographic quotes as quotes | [PR 344/1–2, 4][c344] | — | reference |
| Python stand-ins don't certify a real npm `.cmd` shim | [PR 463/5][c463] | — | tracked: [#346][i346] |
| PowerShell pipelines garble UTF-8 issue bodies | [PR 283/3][c283] | — | applied: [#255][i255], `editing-shared-bodies.md` |
| Codex on Windows starts outside the working directory; calling WSL from Git Bash | [PR 86/7][c86], [PR 89/8][c89] | — | reference |
| After a Windows process-tree kill, a descendant can still hold an inherited handle briefly; give a child's log or stderr a delete-on-close temporary file instead of deleting it after the kill | [PR 823/1][c823] | — | applied: PR #823; [#890][i890] / PR #966 ([`testing-patterns.md` §5](testing-patterns.md#5-windows-handles-appends-and-sockets)) |
| A listening socket the parent keeps across hard-killed, restarted Windows children needs a selector event loop; the proactor rejects a socket an earlier child registered (WinError 87) | [PR 824/1][c824] | — | applied: PR #824 (`tests/test_resume.py`); [#890][i890] / PR #966 ([`testing-patterns.md` §5](testing-patterns.md#5-windows-handles-appends-and-sockets)) |
| On Windows an inherited stdout handle lacks the CRT `O_APPEND` flag and `open('a')` isn't atomic across processes: a writer sharing a file opens its own `O_APPEND` handle and writes each line under a lock; test with the real writers and lines over the buffer size | [PR 833/1][c833] | — | applied: PR #833 (`internal/log_append.py`); [#890][i890] / PR #966 ([`testing-patterns.md` §5](testing-patterns.md#5-windows-handles-appends-and-sockets)) |
| On Windows' proactor loop an `accept` error closes the listening socket while `is_serving()` stays true; check the listener's `fileno()` for liveness | [PR 840/1][c840] | — | applied: PR #840 (`agent_hub.main`), [#890][i890] / PR #966 ([`testing-patterns.md` §5](testing-patterns.md#5-windows-handles-appends-and-sockets)); root cause tracked: [#851][i851] |
| Attribute each pass and skip in the Windows "Run changed test files" step to its file, matching skips by test and reason rather than line number: CI tests the merge ref, so the step also runs files `main` changed and shifts line numbers when `main` moves | [PR 844/1][c844] | [PR 749/2][c749] *related* (a red full-suite step after a green changed-tests step: an untouched test failed and a rerun passed; the flake is tracked in [#751][i751]); [PR 862/1][c862] *related* (an expected skip at `:1502` appeared at `:1516` on the merge ref after `main` moved; `ci-windows-step-logs.md` extraction snippets now strip line numbers and group by file); [PR 935][c935] *related* (running only the changed files under `-n auto` changed test order and exposed a pre-existing ordering bug in an untouched test); [PR 966][c966] *related* (check the original review and exact failing test/context when turning CI incidents into guidance: PR #935 failed in an untouched test inside a changed file, PR #833 passed the changed-file subset yet failed the full suite, and a skip sited in a shared helper cannot clear a changed test that calls it; fixed in PR #966 `ci-windows-step-logs.md`); [PR 1085/2][c1085] *related* (the merge ref pulled `#1083`'s launcher tests into this PR's Windows changed-test step; agents attributed failures by file and rebased; flake filed as [#1094][i1094], fixed in PR #1105; merge-ref scope tracked in [#1071][i1071]) | applied: [#890][i890] / PR #966 (`ci-windows-step-logs.md`); PowerShell snippet check and per-file pass attribution tracked in [#1038][i1038]; keeping changed-test step focused on PR files tracked in [#1071][i1071] |
| A subprocess started from inside a live MCP stdio process (bridge join, tool handlers) passes `stdin=subprocess.DEVNULL`: on native Windows the child inherits the stdio pipe and blocks, and the changed-test step can pass while the full suite hangs | [PR 864/1][c864] | — (earlier: the #65 Windows stdin deadlock fix) | applied: [#950][i950] / PR #1120 (`tests/test_test_hygiene.py` enforces `stdin=` on package subprocess calls) |
| A test that asserts a printed command line or path doesn't hard-code POSIX quoting or `/` separators: Windows renders PowerShell quoting and backslashes; assert the words, or compare with the helper's or `Path`'s own output | [PR 930][c930] | [PR 991/2b][c989] *related* (`r1-1` hard-coded `~/.codex/config.toml`, which Windows renders with backslashes) | reference: loud (Windows CI / round-1 review caught each) |
| On Windows an atomic replace (`os.replace`) still races readers: the replaced file briefly can't be opened (`PermissionError`), so a reader retries with a bound; test it by holding a no-share `CreateFileW` handle until the reader's own denied read | [PR 931][c931] | — | applied: PR #931 ([#902][i902]); [#890][i890] / PR #966 ([`testing-patterns.md` §5](testing-patterns.md#5-windows-handles-appends-and-sockets)) |
| A PID-reuse identity uses only fields the process can't change: on Linux `pid` plus `/proc/<pid>/stat` `starttime`; `comm` changes on `execve` and `PR_SET_NAME`; keep the name only where the start time is coarse (the `ps lstart` fallback) | [PR 932][c932] | — | reference: applied in PR #932; found in review at one round |
| On Windows, `shutil.which` can return the executable suffix (`.EXE`) in different capitalization and searches the current directory for a bare name: compare executable paths with native `Path` equality and look up full candidate paths when the future working directory is unknown | [PR 865/2][c865] | — | reference: applied in PR #865; loud (Windows CI failed) |
| A bare `gh` or `glab` in a Python `subprocess` argument list on Windows finds only `.exe` and skips a `.cmd` shim; resolve it with `shutil.which` and execute the resolved path | [PR 986/3][c986] | — (disposition updated per [PR 1123/2][c1123]) | applied: `dev/edit-shared-body.py` ([#885][i885] / PR #986), hub gates, [#1051][i1051] / PR #1123 |
| Finding a Windows `.cmd` shim with `shutil.which` makes it startable, but `cmd.exe` splits arguments at characters such as `&` (for example in a `glab` API query); keep real-shim tests to safe arguments and verify the resolved command with a mocked `subprocess.run` | [PR 1123/1][c1123] | — (`glab` ships as `.exe` today, so impact is low) | reference: applied in PR #1123; rare/circumstantial |
| An MSYS2 login shell can change `HOME` as well as `PATH`, causing native Git for Windows to miss the user's global `.gitconfig` (`USERPROFILE` fallback applies only when `HOME` is unset); test with `HOME != USERPROFILE` and assert the child `git` process reads the expected config | [PR 996][c996] | — | reference: applied in PR #996; rare/circumstantial (caught in round-1 review) |
| A `.sh` script generated on Windows for Git Bash must convert Windows `PATH` with `cygpath -up` (with a POSIX fallback) rather than exporting raw Windows `PATH`, and must be tested under real Git Bash in Windows CI rather than checking only its text (related to [PR 996][c996]) | [PR 1131/1][c1131] | — (caught in round-1 review `r1-1`) | reference: applied in PR #1131; ordinary competence |
| In Windows PowerShell with Git Bash's GNU `tar` on `PATH`, `git archive \| tar -x -C C:\...` fails because GNU `tar` parses `C:` as a remote host; write a zip/tar file and extract with Python (`git archive --format=zip` + `python -m zipfile -e`, or `tarfile`) | [PR 997, 1003/1][c1003] | [PR 1109/1][c1109] (hit again on native Windows; bob used `git archive --format=zip` with `zipfile`; remedy available: tracked in [#684][i684], not shipped) | tracked: [#684][i684] ([#684 comment][e684] and [#684 comment][e684b] adding the PowerShell archive/extract form to `regression-check.md`) |
| On native Windows, tell a Codex sandbox denial (`WinError 5` on pytest's own scratch directories) apart from a missing symlink privilege (`WinError 1314`): reproduce a privilege failure at base before attributing it, and report a sandbox denial instead of working around it silently | [PR 1109/2][c1109] | — | tracked: [#1165][i1165] (Codex Windows sandbox denial), [#992][i992] (Windows symlink privilege) |
| Windows Defender evidence checks: a command Defender kills can still print normal output and exit `0`, so read events `1116`/`1117` per branch and redirect each rerun to a fresh folder; immediately after an install, `Get-MpComputerStatus` / `Get-MpPreference` (`0x800106ba`) may transiently report AV off during a security-intelligence update, so re-read after a delay or reboot and compare signature versions before reporting protection disabled, and never add exclusions | [PR 1021, 1029/3][c1017] | — | reference: rare/circumstantial Windows VM Defender verification technique |
| On Windows, write long scripts to files instead of inline Bash commands: host Defender can flag inline scripts as false positives (`Trojan:Win32/Ceprolad.A`) | [PR 1023][c1023] | — | reference: rare/circumstantial (loud Defender quarantine on Windows) |
| On Windows, a piped `subprocess.run` with strict UTF-8 decoding can return `stdout=None` after an exception in the pipe-reader thread (causing `json.loads` to raise `TypeError`), whereas POSIX raises `UnicodeDecodeError` directly; handle both outcomes in probes with a fallback and stub both shapes while keeping a real-child valid-UTF-8 test | [PR 964][c964] | — (caught in Windows CI on PR #964) | reference: applied in PR #964 (`internal/opencode_headless.py`); testing doc candidate |
| On Python 3.12.4+ native Windows, `mkdir(mode=0o700)` (and `tempfile.mkdtemp()`, which hardcodes `0o700`) sets a protected `OWNER RIGHTS`-only DACL that blocks Codex's unelevated sandbox token even for reads: use `agent_dir_mode()` for any directory a sandboxed agent must read or write, and keep `0o700` only for credential directories (`token/`, legacy shared state) | [PR 1080/1][c1080] | PR #1001 (`#1000`), PR #1080 (`#1064`: Access Denied on post-run evidence in run `20261218_b1fdb54b`), and PR #1117 (`#1039`: `dev/validate.py` `mkdtemp`) — all recurred after `agent_dir_mode()` shipped in PR #997 (`#995`) | applied in part: PR #997, PR #1001, PR #1080 (`agent_hub_common.agent_dirs.agent_dir_mode`), PR #1117; planned: [triage PR][triage-20261230_61480367] P2 (AST guard), P1 (`testing-patterns.md`) |
| Windows CI's "Run changed test files" step runs under Git Bash (`shell: bash`) while the full suite runs under PowerShell 7 (`pwsh`) on the same elevated runner account: shell-dependent bugs (inherited PowerShell 7 `PSModulePath` breaking Windows PowerShell 5.1 cmdlets like `Get-Acl`) can pass the fast step and fail only in the full suite, and under the elevated runner token Python-created files are owned by `BUILTIN\Administrators` rather than the user SID; drop `PSModulePath` from `powershell.exe` child environments, set and verify the owner explicitly, and report rejection reasons | [PR 1083][c1083] | — (failed three times in the full Windows CI suite after passing "Run changed test files") | applied in part: PR #1083 (`doctor_cleanup.py`); planned: [triage PR][triage-20261230_61480367] P1 |

## Shell and forge CLI

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Edit a shared issue or PR body so that a failure writes nothing | [PR 78/1][c78] | [PR 1052/1][c1052] (bob replaced the published PR description with `gh pr edit --body-file` instead of `dev/edit-shared-body.py plan`/`apply`; remedy available: shipped in [#885][i885] / PR #986) | applied: AGENTS.md, PR #82, `editing-shared-bodies.md`, [#885][i885] / PR #986 (`dev/edit-shared-body.py`); tracked: [#1091][i1091] |
| `set -e` doesn't stop a sequence in Claude Code's Bash tool | [PR 236/2][c236] | — | applied: [#255][i255] |
| `gh -q .body` appends a newline | [PR 236/7][c236] | [PR 789/2][c789] (remedy available: shipped; the procedure was cited but not followed) | applied: `editing-shared-bodies.md`; [#885][i885] / PR #986 (`dev/edit-shared-body.py`) |
| Don't pipe a check through `tail` or `head`; redirect to a file and check `$?` | [PR 789/1][c789] | same run, two agents in both rounds, and on PR #788 (remedy available: AGENTS.md text); [PR 986/1][c986] (Bob ran `2>&1 \| tail -30` while building `dev/validate.py`; remedy available: AGENTS.md text); [PR 1080/4][c1080] (charlie piped targeted pytest and `ruff format --check` through `tail -1`; remedy available: AGENTS.md and [#885][i885] / PR #986) | applied: AGENTS.md Validation; [#885][i885] / PR #986 (`dev/validate.py`); Windows ACL and empty-selection follow-up applied: [#1039][i1039] / PR #1117; tracked: [#1091][i1091] |
| Pass Markdown bodies to `gh` from a file | [PR 294/5][c294] | [PR 560/3][c560] (lesson only) | applied: [#563][i563] (`guides/forge/github.md`, `guides/forge/gitlab.md`, `guides/forge/orchestrator-github.md`, `guides/forge/orchestrator-gitlab.md`) |
| A shared `/tmp` collides across runs | [PR 78/2][c78] | — | applied: [#81][i81] |
| `gh pr view --json headRefOid` lags a push | [PR 78/4][c78] | — | applied: PR #82, forge appendices |
| `addopts = "-q"` hid pytest counts | [PR 78/5][c78] | — | applied: PR #82 |
| `gh pr merge --delete-branch` can delete another worktree | [PR 449/1][c449] | — | applied: PR #449 (no `--delete-branch`) |
| Ancestry doesn't prove a squash merge | [PR 449/3][c449] | — | applied: `robomate clean`, PR #449 |
| A CI wait loop decides "done" from the check states, not `gh pr checks`' exit code (8 while pending, 1 once a check failed), and reports progress between bounded waits | [PR 670/1][c670] | — | applied in part: `guides/worker.md` progress cadence during long waits (#170, PR #294, which predates the run: remedy available); the exit-code part reference |
| `--admin` can't merge past a failing required check; re-run the job | [PR 550/3][c550] | — | reference |
| Script files for multi-hunk edits; `pgrep -f` matches its own loop; `cd dir && cmd &` backgrounds the `cd`; `git stash` with a path (unconfirmed) | [PR 86/5][c86], [PR 89/9][c89], [PR 236/3][c236], [PR 306/5][c306] | — | reference |
| A tool that checks `PATH` for another process removes what its own runner added and treats `UV_RUN_RECURSION_DEPTH` other than `1` as uncertain provenance rather than guessing how many venv entries to strip; a `uv run` script spawning inner `uv run` steps clears `VIRTUAL_ENV`, `UV_RUN_RECURSION_DEPTH` and its own venv `PATH` entry first | [PR 766/2][c766], [PR 865/1][c865] | [PR 986/2][c986] *related* (`dev/validate.py` clears `VIRTUAL_ENV`, `UV_RUN_RECURSION_DEPTH` and its own venv `PATH` entry before running inner `uv run` steps) | applied: PR #766; [#767][i767] / PR #865 (`agent_hub_common/launch_env.py`, `docs/user-guide.md`); [#885][i885] / PR #986 (`dev/validate.py`) |
| Keep the checkout and `HEAD` unchanged while a detached test run or `dev/validate.py` is running | [PR 274][c274] item 1 | [PR 1013/1][c1013] (installer tests compare live source identity against a captured fixture, so mid-run edits during `dev/validate.py` produced misleading stale-installation failures; remedy available: lesson only) | reference: loud and self-correcting |
| `Co-authored-by` trailers separated by a blank line are not parsed as Git trailers (only the last paragraph counts), so GitHub squash-merge with `COMMIT_MESSAGES` silently drops co-author credit; verify with `git interpret-trailers --parse` or write trailers via `git commit --trailer` | [PR 1026/1][c1026] | — (caught in PR #1026 `r1-1`) | reference: rare/circumstantial; caught in round-1 review |
| Flush a recovery notice (`flush=True`) before the destructive step it warns about: redirected stdout is block-buffered, so an unflushed SHA/path notice may not be written before deletion starts | [PR 948][c948] | — (caught in PR #948 `r1-2`) | reference: applied in PR #948; ordinary competence |
| Recursive deletion of recorded paths requires an explicit safety contract for every protected class: bidirectional containment checks on shared state, worktrees and caches; refusing temp roots (including host `/tmp` even when `TMPDIR`/`TEMP`/`TMP` are overridden) and their ancestors while allowing per-agent subdirectories; symlink/junction-free path components; deciding all candidates' eligibility before deleting anything; and launcher-owned liveness scoped per launch | [PR 951][c951] | — (caught in PR #951 `r1-1`–`r1-4`, `r2-1`, `r3-1`) | applied: PR #951 (`packages/cli/src/robomate/clean.py`, `tests/test_clean.py`) |
| Check a path for symlinks before anything resolves or normalizes it, reuse that single `lstat()` result for directory and ownership checks, and test through the settings entry point for each input route | [PR 963][c963] | — (caught in PR #963 `r1-1` and `r2-1`) | reference: applied in PR #963; ordinary competence |
| In GitLab `glab api` recipes, use `-f` for plain text fields (`-F` converts `true`/`false`/`null`/numbers to JSON types), `-F <field>=@<file>` for file-backed fields, and `<file>` placeholders rather than bare working-copy filenames | [PR 602/2][c602] | — | applied: PR #602 (`guides/forge/gitlab.md`, `guides/forge/orchestrator-gitlab.md`) |
| Read GitHub Actions job logs via `gh api --allow-escape-sequences .../jobs/<id>/logs` (without that flag `gh` prints an error line and exits 0), and check job timestamps if using `gh run view --job <id> --log-failed` on a re-run (it can return another attempt's log) | [PR 604/1][c604] | — | applied in part: [`ci-windows-step-logs.md`](ci-windows-step-logs.md) (§2 documents `--allow-escape-sequences` and ANSI stripping); `--log-failed` attempt-mismatch note reference (rare/circumstantial; no recurrence since `ci-windows-step-logs.md` routed job-log reads through `gh api`) |
| Pass a configured float to a command line, log or retry hint with `repr`, not `:g` (`:g` keeps six significant digits, turning `1.999999` into `2`) | [PR 1129/1][c1129] | — (caught in round-1 review `r1-1`) | reference: applied in PR #1129; ordinary competence |
| A Git-based guard must tell "not a repository" apart from a failed check (Git prints "not a git repository" even when `.git` exists with missing `HEAD`, and a timeout must not pass as "nothing to check"); refuse on timeout, start error or damaged metadata | [PR 1134/2][c1134] | — (caught in round-1 review `r1-3`) | reference: applied in PR #1134; ordinary competence |

## Main moved, rebase and merge

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Run counter-sensitive or schema-sensitive tests on a scratch merge with `main`; a clean textual merge can still be a semantic conflict | [PR 294/1][c294], [PR 494/1][c494] | — | reference (scratch-merge technique) |
| Recheck `main` immediately before approval | [PR 237/1][c237] | — | reference (the roadmap part is retired) |
| `git show --remerge-diff` shows a merge's hand edits; diff the PR's change against its base outside the hand-edited files before and after the merge to prove nothing else moved | [PR 494/3][c494] | [PR 598][c598r] *related* (used both commands in focused rebase review `r3` to verify only `docs/development/lessons.md` changed; cost none, saved time) | reference |
| In a REBASE, merge `origin/main` rather than force-pushing, and cite `git range-diff` to show the approved commits unchanged (related to the row above) | [PR 845][c845] | — | applied: `guides/rebase.md` (prefers the merge; `range-diff` makes `conflict_files: []` checkable) |
| `base_behind_main` triggers REBASE even when GitHub says clean; a clean rebase merges without re-review by design | [PR 459/4][c459], [PR 474/2][c474] | [PR 860/2][c860] *related* (a clean rebase still pulled in #859's change to `release_agent` underneath the PR; re-run affected tests and wait for fresh CI on the rebased head, which `guides/rebase.md` step 5 requires) | reference |
| Plan for a REBASE and a CI re-wait before merge | [PR 283/5][c283] | [PR 348/6][c348]; [PR 613][c613] (`main` moved twice after approval; two clean rebases retained approval and cost ~80 min of CI re-waits, exceeding `max_wall_minutes`, see [#336][i336]; lesson only); [PR 864/2][c864] (`main` moved twice after approval, once during an operator-authorized extension; 5 h 04 min against 180; lesson only); [PR 999/1][c999] (`main` moved twice during MERGE; two clean rebases kept approval; 82 min against 180; lesson only); [PR 1131/2][c1131] (`main` moved twice after approval; two clean rebases kept approval and cost ~47 min of CI waits, within 180; lesson only) | reference |
| Don't run a ledger-curation PR alongside a run whose issue marks rows in `docs/development/lessons.md`; sequence them or leave that issue's rows alone, and preserve both sides' sources, recurrences and caveats on a conflict | [PR 598/1][c598] | — | reference: rare/circumstantial (one overlap during initial ledger rollout; no recurrence across 5 subsequent triage runs) |

## CI failures and flakes

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Read the failed step and compare its signature with the change before assigning a repair; an identifiable infrastructure failure justifies a re-run; a passing same-head re-run alone leaves the cause unresolved, and only a matching failure signature on the base corroborates a known flake (not merely a red base) | [PR 344/3][c344], [PR 472/1][c472] | [PR 344/7][c344], [PR 410/2][c410] (infrastructure); [PR 348/4][c348], [PR 466/2][c466] *related*; [PR 599/2][c599] *related* (comparing stopped vs surviving PID in an unchanged test exposed the trampoline mismatch instead of repeated reruns; remedy available: [#588][i588]); [PR 604/2][c604] *related* (red base Windows job was #544 rather than the PR's #575 signature, so base colour alone did not corroborate #575; remedy available: [#588][i588]) | applied: [#588][i588] (`guides/orchestrator.md` `ci == fail` route and merge record) |
| Transient license-download failures | [PR 344/7][c344] | [PR 410/2][c410]; [PR 1012/2][c1012] *related* (PyPI `IncompleteRead` past 3 retries is transient; retry before treating as stale evidence); [PR 1049/1][c1049] (charlie hit three consecutive `IncompleteRead` failures past the script's 3 retries, then a pass on the fourth run; remedy available: [#417][i417]) | applied: [#417][i417] (`dev/dependency-licenses.py` retries `OSError` and `http.client.HTTPException`, including `IncompleteRead`, 3 times) |
| Check the host before blaming the diff for a full-suite failure: run the failing file alone, compare with CI, and report both runs | [PR 1105/3][c1105] | — (failure came from the host's dynamic port range [#1106][i1106], not the PR) | reference: rare/circumstantial ([#1106][i1106] fixed in PR #1109) |

## Requirements and scope

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Requirements live in issue comments too; retrieve the discussion and carry its acceptance items into the review checklist | [PR 432/6][c432] | [PR 457/1][c457] | applied: [#588][i588] (forge appendices read the body and full discussion; `guides/reviewer.md` step 3 carries comment acceptance items) |
| Agreed deferrals and operator-only work need a live tracking URL before `Closes #N` closes the source | [PR 457/1][c457], [PR 459/3][c459] | [PR 784][c784] *related* (row below); [PR 997, 1001][c997] (in both `#995` and `#1000`, which had no triage note, post-merge native Windows `robomate certify codex` verification was routed to `#800` instead of an `operator-run` issue, accepted in review, repeated in closeout, and `Closes` closed both issues with no valid tracking URL; remedy available: shipped in [#588][i588] and [#887][i887] / PR #961) | applied: [#588][i588] (`guides/reviewer.md` step 5; FOLLOW-UP route in `guides/orchestrator.md`, operator-only work goes to an `operator-run` issue); tracked: [#1036][i1036] ([#1036 comment][e1036] broadening `#1036` to tighten `#887` live-validation admission and triage-note rules across guides and `AGENTS.md`) |
| A check that triage removed from merge acceptance still needs an open home where its sign-off is recorded | [PR 784][c784] | [PR 792/1][c792] (lesson only); [PR 788/3][c788] (a next-run observation left with no open home after #736 closed; remedy available: lesson only) | applied: [#887][i887] / PR #961 (`AGENTS.md`, `guides/implementer.md`, `guides/reviewer.md`, `guides/orchestrator.md`); tracked: [#1036][i1036] (worker closeout wording and [#1036 comment][e1036] admission-rule tightening) |
| Map every numbered issue item, including items added in comments, to the diff in a PR-description table; the reviewer checks the table against the issue | [PR 816/1][c816] | — | applied: [#886][i886] / PR #958 (`guides/implementer.md`, `guides/reviewer.md`) |
| Ask the operator once, with the complete final recipe and its inputs (pins, exclusion files, environment variables); ask again before committing a recipe that differs | [PR 755/1][c755] | — | reference: one incident, about 40 minutes |
| An unmet explicit acceptance item is blocking; pass the statement of work verbatim | [PR 294/2–3][c294] | — | applied: [#296][i296], [#297][i297] |
| A plan must not name an unreserved shared counter; reserve before use | [PR 236/1][c236], [PR 259/5][c259] | — | applied: [#409][i409], AGENTS.md |
| A new mandatory step must say when it applies; define every term an agent must act on | [PR 484/2–3][c484] | — | reference |
| Don't name `get_role_guide` as the pre-merge check for a guide change; use `guide_response` from the PR checkout | [PR 484/1][c484] | — | reference |
| The hub enforces one delivered PR per run; split statements that prescribe sequential PRs into separate queued runs rather than putting multiple PRs into one run statement | [PR 1026/2][c1026] | — | tracked: [#1046][i1046] |

## Orchestration and agents

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Fetch the role guide on every assignment, including closeout | [PR 560/1][c560] | [PR 932][c932r] (the reviewer skipped it on a round-2 re-review assignment, per bridge telemetry; remedy available: the worker guide already required it; no cost recorded); [PR 991/2a][c989] (implementer fetched `implementer` once and did not re-fetch for 3 fix rounds or fetch `closeout`; remedy available: worker guide; CI-wait cost in that run tracked separately in [#1041][i1041]) | applied: the closeout source rejection links the closeout guide ([PR #615](https://github.com/RoboNater/robomate/pull/615)); [#564][i564] / PR #874 (agent-facing errors say what to fix); [#927][i927] / PR #1119 (telemetry for role/page skips); open idea in [#564 comment][e564]: trial delivering the guide with the assignment if skips keep costing work |
| Resume a crashed Alice with `takeover=true`, then reconcile | [#3 body/4][c3body] | — | applied: `guides/orchestrator.md`, recovery docs |
| Name the event that sources CLOSE-OUT | [PR 274][c274] item 3 | — | applied: [#275][i275] |
| A small implementer model stalled on design-heavy work; repeated unresolved questions mean Alice should inspect progress | [PR 521/1][c521] | — | reference (#434 covers the mistyped-ID spin) |
| Recovery by accident isn't recovery; check a stuck agent's calls, not its latest output | [PR 432/3–4][c432] | — | applied in part: [#434][i434] |
| Nonblocking findings are worth a fix cycle | [PR 560/4][c560] | — | applied: `guides/reviewer.md`, operator decision |
| To hold a ready PR's merge for a condition outside the workflow, Alice escalates with `ask_user`; the hub refuses `check_merge_gate` while escalated, so the hold survives restarts | [PR 586/2][c586] | — | reference: one occurrence, and the hub's refusal while escalated is already the mechanical hold |
| Never write an issue item as a decision for the orchestrator; when one arrives, route it (the implementer proposes, or `ask_user`) and list it as outstanding if still open at closeout | [PR 816/2][c816] | — | applied: [#886][i886] / PR #958 (`guides/orchestrator.md`) |
| Check that the target issue is still open, and not delivered by a merged PR, before the first IMPLEMENT | [PR 830 duplicate run/1][c830d] | — | applied: [#849][i849] / PR #858 (`start-run` refuses it) |
| Escalate a finding whose fixes keep missing | [PR 344/5][c344] | — | reference (the orchestrator guide escalates repeated disagreement) |
| Cite the operator question id wherever authority is claimed | [PR 390/3][c390] | — | reference |
| `Closes #N` on an evidence-only PR closes the issue early | [PR 390/4][c390] | [PR 715/1][c715] *related* (row below) | tracked: [#389][i389] |
| A PR body never puts a closing keyword (close, fix, resolve and variants; on GitLab also implement) before an issue the PR must not close, even in prose, and keeps intended `Closes #N` references in plain text (not inside backticks); check the forge's closing-issues list against the intended `Closes` set before merge (re-reading after a few seconds if a post-edit read is stale) | [PR 715/1][c715] | [PR 858/1][c858] (validation prose put a closing verb next to an unrelated issue number, feeding an accidental link into #849's startup preflight; remedy available: lesson only, predated [#897][i897] / PR #980); [PR 896][c896] (a warning, `closes #3`, and a quoted example, `resolve #465`, closed both on merge until the operator [reopened #3][c896o] and #465; remedy available: this row and `lessons-triage.md`'s "include no `Closes #3`", not followed); [PR 978][c978c], [PR 978 batch/1][c978b] *same incident* (checklist phrase `close #906` closed `#906` at merge despite declaring no `Closes` lines; run served `acb24db` before [#897][i897] / PR #980 shipped); [PR 987/1][c987] *related* (intended `Closes` wrapped in backticks was ignored by GitHub; caught in round-1 review, and the first read after editing the body lagged before reporting `#901`); [PR 1090][c1090] *related* (Alice's implement assignment relayed `"Part of #22" (Step 5 closes #22 — do not close #22 here)` from the issue, bob copied it into the PR, and GitHub listed `#22` in `closingIssuesReferences`; caught in round-1 review; remedy available: [#897][i897] / PR #980 merge gate and reviewer check) | applied: [#897][i897] / PR #980 (`merge_gate.py`, `gitlab_gate.py`, `guides/orchestrator.md`, `guides/reviewer.md`); backticked-`Closes` and relayed-assignment-prose parts reference (cheaper to repeat than to carry; caught in round-1 review and blocked mechanically by the merge gate) |
| State what each role decides and what it doesn't, and name the actor for every decision (who proposes, who checks) | [PR 641 pattern/1–4][c641p] | — | applied: PR #641 (`docs/mvp-spec.md` §5 role principle and decision-ownership table; AGENTS.md "What this is") |
| After an approval that needs no further task, or the operator's authorization to continue, the next hub read is `check_merge_gate`; once `check_merge_gate` passes, merge immediately without calling a blocking `wait_for_event(ack=...)` (keep the approval delivery unacknowledged until merge finishes, or ack with `timeout_s=0`), and once every worker's closeout report is in, assign CLOSE-OUT immediately; wait only for what the hub reports | [PR 765/2][c765] | [PR 919][c919] *related* (after the operator authorized continuing past `ci_watch_expired`, Alice went back to `wait_for_event`; the hub had deleted the CI watch, so no `ci_settled` came, and an approved green head waited about 48 minutes until the operator interrupted; remedy available: `guides/orchestrator.md`); [PR 947][c947] *related* (Alice acknowledged the approving review delivery during the CI wait contrary to `guides/orchestrator.md`'s hold rule, though the retained event ID still sourced closeout without delivery impact; remedy available: `guides/orchestrator.md`); [PR 958][c958] (after `check_merge_gate` passed, Alice called `wait_for_event(ack=...)` without `timeout_s` before merging and stalled 1800 s; remedy available: `guides/orchestrator.md`, already recorded in [#937 comment][e937b]); [PR 984][c984] (after `get_closeout_reports` showed both workers had submitted and only Alice's own report remained, Alice called `wait_for_event` and stalled 1800 s; remedy available: `guides/orchestrator.md`, tracked in [#937][i937]) | applied: [#937][i937] / PR #1076 (re-arm CI watch and hub nudge for ready-gate/post-approval stalls, including [PR #947 P3 comment][e937] and [comment][e937b]) |
| Call `request_closeout_reports` before assigning `CLOSE-OUT` | [PR 1005/2][c999] | — (reversed by 3 s in run `20261214_3b407c55`; harmless because worker reports still landed `collected_before_closeout`) | reference: rare/circumstantial (`guides/orchestrator.md` already orders `request_closeout_reports` first) |
| After a NONBLOCKING result that moves the head, RE-REVIEW before the FOLLOW-UP for a declined finding; after a clean REBASE, re-check the gate on the new head | [PR 688/4][c688] | — | reference: the orchestrator did it right; `guides/orchestrator.md` NONBLOCKING and REBASE cover it |
| Check typed result payloads before submitting | [PR 476/6][c476] | [PR 821 and 823][c476r] (three shape errors outside #478's scope, each retried within seconds) | applied: [#478][i478] (ReviewerResult finding IDs); other shapes reference: the hub's schema validation rejects them with a clear error, at one retry each |
| An agent's own memory doesn't carry to the next run | [PR 78/3][c78] | — | reference |
| Check when a shared-body edit happens, not only what it says | [#3 body/3][c3body] | — | reference |
| Plan bookkeeping needs an owner; coordinate parallel planning PRs | [PR 78/7][c78], [PR 237/2][c237] | — | reference |
| Pairing waits, single-worker starts, idle workers, wall-time budgets | [PR 86/8][c86], [PR 89/6][c89], [PR 89/10][c89], [PR 379/8][c379] | — | reference |
| Grant filesystem access only from run-assigned metadata | [PR 521/2][c521] | — | reference |
| Prompts given to models must explicitly name an omitted optional parameter (for example "call `await_assignment` without `timeout_s`") rather than leaving it unmentioned, and pin each prompt variant in tests: leaving an optional parameter unmentioned lets a model invent a value (such as `timeout_s=60`) and anchor on its own call history | [PR 970][c970] | — (hit in 3/3 Codex `0.174.0` certification attempts in #969; `guides/worker.md` already said to omit `timeout_s`) | applied: PR #970 (`certify.py`, `endurance.py`), [#1053][i1053] / PR #1110 |
| An orchestrator's first-launch prompt and `join` response must carry the same kickoff (`get_state`, `start_workflow`) and turn-retention instructions as its resume prompt, and name its role skill rather than relying on an uninvoked skill | [PR 629/1, 3][c629] | [PR 1152/3][c1152] *related* (the worker guide arrives only in the `join` response, so instructions needed for the first `join` call such as passing `join_grant` belong in the skill and tool description; caught in round 1) | applied: [#633][i633] / PR #634 (`internal/launcher_common.py`, `scripts/agent-launcher.py`, `guides/orchestrator.md`); live check tracked: [#631][i631] |
| Keep agent-facing tool output under harness truncation limits (deliver large guides by reference/pages), and read the full saved file or every page whenever tool output is truncated | [PR 629/2][c629] | [PR 1135/1][c1135] *related* (growing `guides/orchestrator.md` can exceed the 18 KB page limit, caught only by `tests/test_worker_tools.py` `test_orchestrator_can_refetch_complete_guide_in_pages` in the full suite; check the page count when adding to the guide) | applied: PR #629 (paged orchestrator guide), `guides/orchestrator.md`, `guides/worker.md`; live check tracked: [#631][i631] |
| When stopping bridge heartbeats, keep the one-time shutdown `detach` heartbeat (run `tests/test_m6_measurement_tools.py` when changing heartbeats) | [PR 1144][c1144] | — (full suite caught it at the cost of one CI cycle) | reference: loud and self-correcting; applied in PR #1144 |
| Run hubs from a checkout on `main` (or at the bridges' revision), not from a work branch; serving from a draft branch produces bridge-mismatch warnings and ties run provenance to a branch about to be deleted | [PR 978 batch/3][c978b] | — | reference: rare/circumstantial (loud bridge-mismatch warning; one-off operator checkout choice) |

## Harnesses and sandboxes

| Lesson | Sources | Recurred | Disposition |
|---|---|---|---|
| Codex's legacy `read-only` sandbox turns networking off: a read-only agent that reads the forge needs a named read-only profile with networking on, checked against managed requirements | [PR 815/1][c815] | — | applied: PR #815 (`check_post_run_codex_policy`, `agent-recovery.md`) |
| On native Windows, choose the Codex sandbox backend separately from the filesystem permission profile (related to PR 86/7) | [PR 815/2][c815] | — | applied: PR #815 |
| State a containment claim with the reach and version that were measured; name the tools and link the evidence | [PR 821/1][c821] | — | reference: applied in PR #821; re-measuring newer `agy` versions is tracked in [#783][i783] |
| Carry how an agent was launched to the hub explicitly; a manual bridge's fallback wait profile looks the same as a launched agent's | [PR 847/1][c847] | — | applied: PR #847; [#852][i852] / PR #983 (negotiated wait profile recorded durably at join; rejoin reports unknown) |
| In the Claude Code sandbox, run `git worktree add` and `remove` unsandboxed, giving the absolute `$TMPDIR` path the sandbox prints | [PR 667/1][c667] | — | applied: [`regression-check.md`](regression-check.md) (`git worktree add` fallback outside the sandbox; never `cd "$TMPDIR/…"` across sandbox modes) |
| In the Claude Code sandbox each Bash call has its own network: start, check and stop a smoke hub in one script | [PR 667/3][c667] | — | applied: [#668][i668] / PR #735 (`guides/worker.md`, [`smoke-hub.md`](smoke-hub.md)) |
| In sandboxed Claude Code Bash on Linux, a background job (`&`, `nohup`) dies when the call returns: probe the route or run long validation in the foreground | [PR 738/2][c738] | [PR 768][c768r] (`nohup`; remedy available: the worker guide's probe rule; a progress note said the suite was running when it wasn't); [PR 873][c873] *related* (a bounded foreground polling loop of 600 s or more was moved to the background; keep each foreground poll under the tool timeout); [PR 1012/3][c1012] (background `&` job died when sandboxed Claude Code Bash call ended; remedy available: worker guide, tracked in [#774][i774]); [PR 1009/1][c1009w] *related* (in interactive Claude Code, `Monitor` and background notifications arrive only after the turn ends; use a bounded foreground poll instead) | tracked: [#774][i774] (its body records the sandboxed Bash incidents; interactive turn retention tracked in [#1010][i1010]) |
| A guide's "cannot in the sandbox" may hold only for the default grants | [PR 780/3][c780] | — | applied: [#395][i395] / PR #933 (Linux uv and gh cache write grants, the guides' `.claude/` placeholder note) |
| In a sandbox that hides SSH keys, read forge git state over HTTPS: fetch a PR head from `https://github.com/<repo>.git refs/pull/N/head`, and check a remote branch with `gh api repos/<repo>/branches/<ref>`. A 404 alone doesn't prove the branch is absent, because GitHub also returns 404 when the credentials lack access: first read a known-good branch with the same credentials, then require the branch-specific `Branch not found` 404 | [PR 920, 934][c920] | [PR 1012/3][c1012] (SSH fetch failed when sandbox hid keys; remedy available: tracked in [#945][i945]) (7 of 16 post-run reviews in one batch hit it); [PR 1054/2][c1054] (charlie's sandbox rejected SSH fetch, worked on unsandboxed retry; remedy available: tracked in [#936][i936], shipped since in PR #1133); [PR 1076/2][c1076] (charlie retried failed SSH fetch with `dangerouslyDisableSandbox`, which config auto-accepted; remedy available: tracked in [#936][i936], shipped since in PR #1133); [PR 1077/1][c1077] (charlie hit SSH failure and fetched `pull/1077/head` over HTTPS; remedy available: tracked in [#936][i936], shipped since in PR #1133); [PR 1078][c1078] (charlie and post-run review both hit SSH `Permission denied` in the sandbox; post-run fixed by PR #1081, reviewer side shipped since in [#936][i936] / PR #1133); [PR 1087/2][c1087] (charlie ran `git fetch` unsandboxed instead of HTTPS `refs/pull`; remedy available: tracked in [#936][i936], shipped since in PR #1133) | applied: PR #1081 ([#945][i945]; post-run prompt and Claude allow rules use read-only `gh api`/`glab api` branch checks); [#936][i936] / PR #1133 (`sandbox.allowUnsandboxedCommands=false` and HTTPS fetch in worker/reviewer guides); 404 rule corrected to match the guides from [PR #1133](https://github.com/RoboNater/robomate/pull/1133#issuecomment-8014067096) (r1-1); the technique reference |
| A Windows CI step-log download names the specific `productionresultssa<N>` blob host; the auto-mode classifier refuses a `*.blob.core.windows.net` wildcard | [PR 599/4][c599] | [PR 935][c935r] (remedy available: [`ci-windows-step-logs.md`](ci-windows-step-logs.md) already said so, not followed) | applied: `ci-windows-step-logs.md`; reference: loud and self-correcting |
| Mutation-check from a `git archive` scratch copy with the workspace venv and the copy's `packages/*/src` first on `PYTHONPATH` (confirming each patched module loads from the copy), because `git worktree add` and `uv sync` inside the scratch copy fail in the sandbox | [PR 599/4][c599], [PR 667/2][c667] | [PR 602 follow-up][c602f] (`git archive` + workspace `.venv` still needed while `workspace_setup` resolved the empty-uv-cache workaround from PR #599/4; remedy available: lesson only); [PR 854][c854] (hit blocked `uv sync` in a `git archive` copy and solved it with workspace `.venv` + `PYTHONPATH`; remedy available: PR #848 shipped `regression-check.md` hours earlier); [PR 1085/3][c1085] *related* (`python -I` ignores `PYTHONPATH`, so a scratch-copy benchmark run with `-I` silently used the workspace code; caught by charlie's import-location check) | applied: [`regression-check.md`](regression-check.md) (workspace venv + `PYTHONPATH` recipe); `workspace_setup` resolved the empty-uv-cache workaround (#593 / PR #599); `python -I` warning tracked: [#684][i684] ([#684 comment][e684b]) |
| In Claude Code `--permission-mode dontAsk`, `permissions.allow` rules — even exact `Bash(cat -- <path>)` rules — do not permit commands on files outside the working directories; pass those directories with `--add-dir` and add every newly added directory not already covered to `denyWrite` (never add the token directory or its ancestors/descendants) | [PR 1031][c1031] | — | applied: PR #1031; live confirmation applied: [#1032][i1032] / PR #1126 |
| The keep-turn guide rule alone (`#396`) does not keep an interactive Claude Code worker in its `await_assignment` loop (stalled ~7.5 hours waiting for user input); interactive turn retention needs a mechanical guard (a Stop hook, or headless/print mode) | [PR 1009][c1009] | — | tracked: [#1010][i1010] |
| A credential-free investigation can still exercise real credentials through a keyring-backed CLI (for example `agy` with Windows Credential Manager inside an empty isolated `HOME`/`AGY_HOME`): disclose harness-mediated credential use in evidence provenance and check for it in review whenever real credentials are forbidden | [PR 1016][c1016] | — | reference: applied in PR #1016 (caught in round-1 review `r1-1`; rare/circumstantial; `agy` auth applied in [#1014][i1014] / PR #1083; shared credentials live check tracked in [#1015][i1015]) |
| Claude Code's `sandbox.excludedCommands` is syntax-sensitive (on `2.1.337` only `"robomate forge*"` matched) and behaves like a plain string prefix; audit every existing CLI subcommand for prefix overlap before calling an exclusion narrow (`robomate forget` shares `"robomate forge*"`) | [PR 977][c977] | — | applied: [#1034][i1034] / PR #1147 (prefix overlap audit/guard); live check tracked in [#1035][i1035] |
| Keep `guides/post-run-prompt.md` harness-neutral: it is rendered for every post-run harness, so harness-specific allow rules and sandbox details belong in each harness's launcher settings | [PR 856][c856] | — | reference: applied in PR #856; ordinary competence (caught in round-1 review, stayed neutral across PR #864 and PR #1031) |
| `dev/validate.py`'s `license-check`/`license-update` need `files.pythonhosted.org` and `pypi.org` in a proxied sandbox when `.cache/dependency-licenses/` is cold; rerun only those steps with the hosts allowed | [PR 1080/3][c1080], [PR 1054/2][c1054] *related* | — (also seen in run `20261220_73622cbc`) | reference: loud and self-correcting (opening PyPI globally in the default sandbox is outside `#593`'s boundary) |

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
| Ask the real OpenCode CLI for effective permissions | [PR 521/3][c521], [PR 872][c872] *related* (evaluate permission rules last-match-wins, as `test_opencode_v2_doctor_grants_selected_roots` does, so a test checks rule order), [PR 984][c984t] *related* (test read-only permission grants nested inside writable roots to confirm write/edit inheritance is blocked) | reference |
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
| For a packaging change, a sandboxed reviewer can mutation-check by `uv tool install` of the mutated copy into a fresh `UV_TOOL_DIR`, when PyPI is allowed per command | [PR 755/2][c755] | reference |
| A wait whose synchronous poll outlasts its timeout returns without suspending, and a caller that retries at once starves the loop, in-test `asyncio.timeout` included; confirm a suspected hang with an external `timeout` | [PR 716/1][c716], [PR 875][c875] *related* (reproduce it deterministically: advance the frozen clock inside the synchronous poll, and bound the retries in a finite loop so the regression fails on a peer-progress assertion) | applied: [#717][i717] / PR #875 (the hub helper yields); the external-`timeout` and frozen-clock techniques reference (testing doc candidate) |
| A test that freezes the clock and stubs a sleep, wait or child run must advance the clock in the stub by the time it stands in for | [PR 728/1][c728] | reference (testing doc candidate) |
| A view built from rows that change later needs a test with distinct created, updated and event times that asserts which state appears at which time | [PR 756/1][c756] | reference (testing doc candidate) |
| Test a derived per-agent state as a matrix (every run state × holding, working, idle, released, lost), with liveness first in the precedence | [PR 715/2][c715] | reference |
| `pytest -k` also filters node IDs named explicitly; a leak assertion needs a fixture name that can't occur in the fixed text | [PR 688/2–3][c688], [PR 1148/4][c1148] *related* (a documented `-k` filter must select every new test; check the selected count) | reference |
| Investigations: check the environment before a long run; run nested-sandbox probes on the host; detached recipe for long test files | [PR 550/1][c550], [PR 284/5][c284], [PR 410/5][c410] | reference |
| To force worker loss inside `assign_task` for a mutation check, call `store._lose_agents(conn, "9999-12-31T00:00:00Z")`; a small `HubStore.sweep(...)` didn't reach loss there | [PR 918][c918] | reference |
| In Uvicorn shutdown-hold tests, assert the in-flight request's HTTP outcome and check for ASGI exceptions rather than asserting against Uvicorn's shutdown-timeout log (its real-time grace period covers client connection cleanup and can fire with zero cancelled tasks) | [PR 987/2][c987] | reference (applied in PR #987) |
| Test the installer's default (no `--ref`) selection path against real Git history; equal version numbers can name different commits, so downgrade checks require an ancestry check, not just version comparison | [PR 1012/1][c1012] | reference (applied in PR #1012) |
| Test exact-file matching separately from subtree matching (including a runnable lookalike inside a directory named like a launcher), and for parent-process attribution test non-cyclic PID reuse plus both cases where only one creation time is known | [PR 1009/2][c1009w] | reference (applied in PR #1009) |
| VBox `keyboardputstring`: keep strings short, pause ~15 s after opening Windows Terminal, and verify output files rather than trusting screenshots (long first lines can drop or garble characters) | [PR 1021/2][c1017] | reference |
| When testing a harness behind a Windows `.cmd` wrapper, trigger the interrupt through a file rather than inherited stdin, and capture launcher output before diagnosing a readiness timeout (related to PR 463/5) | [PR 862/2][c862] | reference |
| To test an unreadable Git ref, write a loose ref file pointing to a missing object, since `git update-ref` refuses nonexistent objects | [PR 948][c948c] | reference |
| In an in-process flow test with a `TaskGroup` and frozen clock, capture text inside the `TaskGroup` and assert after the group exits so a failed assertion does not leave cleanup hanging on an unacknowledged release (related to PR 716/1) | [PR 955][c955] | reference (testing doc candidate) |
| When a single forge read becomes paginated, preserve any decision already established by page one rather than letting a later page failure overwrite it; test with page one decisive on issue state alone and page two failing | [PR 962][c962] | reference (applied in PR #962) |
| Patching `module.subprocess.run` mutates the shared `subprocess` module globally so unrelated discovery Git calls hit the stub (and raising on unexpected calls can disappear under `suppress(Exception)`); match intended calls in the stub and forward all others to the saved original runner | [PR 972][c972] | reference (testing doc candidate) |
| Replay the incident's original failing input (such as a real PR description) verbatim as a regression test case; a shortened hand-written fixture can fail while the real input still passes | [PR 980][c980] | reference (applied in PR #980) |
| Test an advisory text check against the exact neutral wording the guide prescribes as a negative case through the real tool on each transport (MCP and RPC) | [PR 982][c982] | reference (applied in PR #982) |
| Put thread tracebacks in the assertion message (`assert not errors, "\n\n".join(errors)`) rather than relying on `assert not errors` (pytest's `saferepr` truncates operands to ~240 chars in CI), and verify by planting a failure under `CI=true uv run --locked pytest -n auto` | [PR 607/1][c607] | reference: applied in PR #607; caught in round-1 review (testing doc candidate) |
| A coroutine watchdog can't enforce its deadline while synchronous work blocks its event loop (and `asyncio.to_thread` joins the default executor at shutdown); move blocking work onto a daemon thread awaited via `asyncio.wrap_future`, and reproduce timeout bugs with both blocking and cooperative delays | [PR 613/1][c613] | applied: [#575][i575] / PR #613 (`packages/hub/src/agent_hub/app.py`); reproduction technique reference |
| Keep the hub's background stall sweep out of exact-output tests that pin timestamps into the past: retire live workers before pinning, raise `HUB_SWEEP_INTERVAL_S`, and assert `store.sweep_stalls() == []` | [PR 860/1][c860] | reference: applied in PR #860 (testing doc candidate) |
| Dev or measurement scripts that start `robomate mcp` bridges must give them a fixed non-git `cwd` (like conftest's `isolated_cwd`), so a clone-lane workspace file doesn't refuse join and `workspace_path` doesn't skew byte measurements | [PR 1088][c1088] | reference: applied in PR #1088; caught in round-1 review `r1-1` |
| Make the first call to a cached, platform-dependent handle (such as `_kernel32()`) under the real platform in a session-scoped autouse fixture so tests faking `sys.platform` cannot poison the cache | [PR 1105/1][c1105] | reference: applied in PR #1105; loud (Windows CI failed; testing doc candidate) |
| When the real value equals what a regression would hardcode (e.g. `agent_dir_mode()` returning `0o700` on POSIX), test with a different patched value (`0o755`) paired with one real-value check on the motivating platform | [PR 1117][c1117] | reference: applied in PR #1117; ordinary competence (testing doc candidate) |
| In-process rehearsals of several runs (`test_m6_acceptance.py`) need three setup steps: abandon `hub_store`'s initial active run, record direct `HubStore` calls in `CallAccounting`, and pass `takeover=True` when workers stay joined across runs | [PR 1128][c1128] | reference: applied in PR #1128 (testing doc candidate) |
| Closing a worker bridge (`WorkerHubClient.close()`) sends a graceful detach rather than crashing: keep the old bridge open and assert it still owns the task before a `takeover=true` crash-takeover join | [PR 1130/1][c1130] | reference: applied in PR #1130; caught in round-1 review `r1-1` (testing doc candidate) |
| Counting task rows misses duplicate `task_completed` events: assert each event's `task_id` and the run's exact list of completion events | [PR 1130/2][c1130] | reference: applied in PR #1130; caught in round-1 review `r1-2` |
| Call accounting is buffered in the hub process, so a killed hub loses unwritten rows: wait for the rows to appear in the database before killing the hub, not for a fixed time | [PR 1130/3][c1130] | reference: applied in PR #1130 (testing doc candidate) |
| A temporary directory is not necessarily outside a Git checkout: set `GIT_CEILING_DIRECTORIES` in each client's own environment (never in process-wide `os.environ`) and test overlapping workers | [PR 1134/1][c1134] | reference: applied in PR #1134; caught in review `r1-2`/`r3-1` (testing doc candidate) |
| Don't mark a derived default (such as `stall_action_after_min`) as explicitly set in `model_fields_set`: re-derive after merging all settings, store on save, and compare validated policy objects in tests | [PR 1146][c1146] | reference: applied in PR #1146; ordinary competence |
| In a before-and-after comparison, normalize "absent" and "present but empty" to the same value so a fresh idle join does not count as progress | [PR 1148/2][c1148] | reference: applied in PR #1148; caught in round-1 review `r1-1` |
| Raising inside a `with database(...)` block discards audit rows written in the same transaction: commit the refusal's audit row before raising and test that it persists | [PR 1152/1][c1152] | reference: applied in PR #1152; caught by self-reread before merge |
| On native Windows, pytest's `tmp_path` is itself `0o700`, so child directories show `D:` with inherited (`ID`) ACEs rather than `D:P`; assert non-`D:P` plus `ID` for inheritance and `D:P` for private directories | [PR 1080/2][c1080] | applied: PR #1080; planned: [triage PR][triage-20261230_61480367] P1 (`testing-patterns.md`) |
| A fixture for hub run state must model the real lifecycle — queued at submit, agents check in with `workflow_id NULL`, then activation — because activating the run before joins hides attribution gaps (related to [PR 765/1][c765] and [PR 806/1][c806]) | [PR 1084][c1084] | reference: ordinary competence; caught in round-1 review (`r1-1`, fixture fixed in PR #1084; testing doc candidate) |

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
[i684]: https://github.com/RoboNater/robomate/issues/684
[i700]: https://github.com/RoboNater/robomate/issues/700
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
[i927]: https://github.com/RoboNater/robomate/issues/927
[i937]: https://github.com/RoboNater/robomate/issues/937
[i943]: https://github.com/RoboNater/robomate/issues/943
[i945]: https://github.com/RoboNater/robomate/issues/945
[i949]: https://github.com/RoboNater/robomate/issues/949
[i950]: https://github.com/RoboNater/robomate/issues/950
[i960]: https://github.com/RoboNater/robomate/issues/960
[i979]: https://github.com/RoboNater/robomate/issues/979
[i1010]: https://github.com/RoboNater/robomate/issues/1010
[i1014]: https://github.com/RoboNater/robomate/issues/1014
[i1015]: https://github.com/RoboNater/robomate/issues/1015
[i1032]: https://github.com/RoboNater/robomate/issues/1032
[i1034]: https://github.com/RoboNater/robomate/issues/1034
[i1035]: https://github.com/RoboNater/robomate/issues/1035
[i1036]: https://github.com/RoboNater/robomate/issues/1036
[i1037]: https://github.com/RoboNater/robomate/issues/1037
[i1038]: https://github.com/RoboNater/robomate/issues/1038
[i1039]: https://github.com/RoboNater/robomate/issues/1039
[i1040]: https://github.com/RoboNater/robomate/issues/1040
[i1041]: https://github.com/RoboNater/robomate/issues/1041
[i1046]: https://github.com/RoboNater/robomate/issues/1046
[i1048]: https://github.com/RoboNater/robomate/issues/1048
[i1050]: https://github.com/RoboNater/robomate/issues/1050
[i1051]: https://github.com/RoboNater/robomate/issues/1051
[i336]: https://github.com/RoboNater/robomate/issues/336
[i575]: https://github.com/RoboNater/robomate/issues/575
[i601]: https://github.com/RoboNater/robomate/issues/601
[i631]: https://github.com/RoboNater/robomate/issues/631
[i633]: https://github.com/RoboNater/robomate/issues/633
[i733]: https://github.com/RoboNater/robomate/issues/733
[i1053]: https://github.com/RoboNater/robomate/issues/1053
[i936]: https://github.com/RoboNater/robomate/issues/936
[i992]: https://github.com/RoboNater/robomate/issues/992
[i1071]: https://github.com/RoboNater/robomate/issues/1071
[i1094]: https://github.com/RoboNater/robomate/issues/1094
[i1106]: https://github.com/RoboNater/robomate/issues/1106
[i1155]: https://github.com/RoboNater/robomate/issues/1155
[i1160]: https://github.com/RoboNater/robomate/issues/1160
[i1164]: https://github.com/RoboNater/robomate/issues/1164
[i1165]: https://github.com/RoboNater/robomate/issues/1165
[i895]: https://github.com/RoboNater/robomate/issues/895
[i1091]: https://github.com/RoboNater/robomate/issues/1091
[i1093]: https://github.com/RoboNater/robomate/issues/1093
[i1171]: https://github.com/RoboNater/robomate/issues/1171
[i1172]: https://github.com/RoboNater/robomate/issues/1172
[i1173]: https://github.com/RoboNater/robomate/issues/1173
[e286]: https://github.com/RoboNater/robomate/issues/286#issuecomment-7012046991
[e564]: https://github.com/RoboNater/robomate/issues/564#issuecomment-7012047562
[e589]: https://github.com/RoboNater/robomate/issues/589#issuecomment-7089078777
[e684]: https://github.com/RoboNater/robomate/issues/684#issuecomment-7860592924
[e684b]: https://github.com/RoboNater/robomate/issues/684#issuecomment-8208831231
[e895]: https://github.com/RoboNater/robomate/issues/895#issuecomment-7901824741
[e937]: https://github.com/RoboNater/robomate/issues/937#issuecomment-7636001413
[e937b]: https://github.com/RoboNater/robomate/issues/937#issuecomment-7857214915
[e1036]: https://github.com/RoboNater/robomate/issues/1036#issuecomment-7860592492
[e1037]: https://github.com/RoboNater/robomate/issues/1037#issuecomment-7861854030
[e1040]: https://github.com/RoboNater/robomate/issues/1040#issuecomment-7860593111
[e1155]: https://github.com/RoboNater/robomate/issues/1155#issuecomment-8208831527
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
[c865]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554721728
[c983]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857240451
[c984]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857240820
[c984t]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857241159
[c978]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857241573
[c978c]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857241964
[c1031]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859361766
[c997]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859361960
[c1009]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859362166
[c1016]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859362404
[c1023]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859362625
[c985]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859362917
[c986]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859363283
[c987]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859363704
[c988]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859363942
[c989]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859364211
[c996]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859364490
[c1012]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859364801
[c1013]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859365055
[c994]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859365312
[c1003]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859365786
[c999]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859366248
[c1009w]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859366544
[c1017]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859366750
[c1026]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859366974
[c1030]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7859367195
[c861]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554720378
[c862]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554721067
[c947]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857231397
[c947s]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857231832
[c948]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857232261
[c948c]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857232669
[c951]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857233076
[c951g]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857233477
[c955]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857233920
[c955c]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857234285
[c958]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857234638
[c959]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857235005
[c959c]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857235377
[c961]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857235727
[c962]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857236090
[c963]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857236494
[c964]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857236877
[c966]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857237238
[c968]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857237621
[c970]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857238001
[c972]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857238386
[c977]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857238821
[c980]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857239224
[c982]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857239637
[c982r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7857240059
[c598r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7031176139
[c598]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7031176423
[c599]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7038902412
[c602]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7041507769
[c602f]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7041906990
[c604]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7045356085
[c607]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7054855879
[c613]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7062682994
[c614]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7062760155
[c612]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7062901833
[c629r]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7079821818
[c629]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7080346536
[c896o]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7550570744
[c854]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554715987
[c856]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554716602
[c857]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554717260
[c858]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554718142
[c859]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554718929
[c860]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7554719604
[c1085]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901828829
[c1087]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901829109
[c1088]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901829418
[c1090]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901829681
[c1105]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050241107
[c1110]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050241593
[c1109]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050242053
[c1117]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050242519
[c1120]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050243026
[c1119]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050243503
[c1123]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050244058
[c1128]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050244576
[c1129]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050245134
[c1130]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050245634
[c1131]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050246145
[c1133]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050246676
[c1135]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050247168
[c1136]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050247645
[c1144]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050248167
[c1134]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050248639
[c1145]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050249113
[c1146]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050249611
[c1147]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050250079
[c1148]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050250592
[c1152]: https://github.com/RoboNater/robomate/issues/3#issuecomment-8050251084
[c978b]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901825592
[c1049]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901825880
[c1052]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901826195
[c1054]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901826484
[c1076]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901826780
[c1077]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901827092
[c1078]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901827394
[c1080]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901827709
[c1081]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901827952
[c1084]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901828261
[c1083]: https://github.com/RoboNater/robomate/issues/3#issuecomment-7901828533
[triage-20261208_3c0871aa]: https://github.com/RoboNater/robomate/pull/884
[triage-20261209_c8ee6cdf]: https://github.com/RoboNater/robomate/pull/896
[triage-20261211_7f3dc52f]: https://github.com/RoboNater/robomate/pull/947
[triage-20261219_954c04a5]: https://github.com/RoboNater/robomate/pull/1049
[triage-20261219_409ec7b3]: https://github.com/RoboNater/robomate/pull/1052
[triage-20261219_b896b45d]: https://github.com/RoboNater/robomate/pull/1054
[triage-20261230_9541c050]: https://github.com/RoboNater/robomate/pull/1170
[triage-20261230_61480367]: https://github.com/RoboNater/robomate/pull/1174
