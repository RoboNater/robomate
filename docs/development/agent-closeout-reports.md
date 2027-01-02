# Decision: per-agent closeout reports belong in the hub

Investigation: [#97](https://github.com/RoboNater/robomate/issues/97).
Decision: collect immutable per-agent retrospectives in the hub before worker
release and show them in the §7.3 run report. #215 introduced collection,
#356 added status and private per-author exports at done, and #357 added the
appendix, abandoned-run exports and hub-only reporting. The
[MVP spec](../mvp-spec.md#73-close-out-14-15-16) is the design of record.

## Why a separate artifact

§7.3's implementer-only `CloseoutResult` answers which issue, nit or reason
disposes of each pending finding, and which process steps were completed.
Every agent's retrospective answers what it did, what remains, and what it
learned. Folding these into a task result would exclude Alice and complicate
reviewer results. A markdown blob would preserve readability but prevent
status, outstanding-item indexing and verified-claim labeling without parsing
prose. Use typed fields with short free-text values; render Markdown from them.

`CloseoutResult` remains the authoritative disposition record. A retrospective
does not resolve a finding, approve a SHA, prove a test passed or authorize an
action. Reviewer observations still enter the pending set through typed
nonblocking findings. Before assigning closeout, Alice can pass additional
report observations to the implementer for judgment; the hub must not silently
turn those observations into required findings or automatically file issues.

## Collection and release

Choose an explicit pre-release collection step. After review/merge, Alice
requests worker reports, while their bridges and sessions are alive. With no
open work task, `await_assignment` may return
`{closeout_requested: true, run_id, deadline, instructions, closeout_context}`
instead of a task; the worker submits its report and returns to its normal
assignment wait. `closeout_context` carries only the pending-findings snapshot. Requests persist
across hub/bridge restarts, wake existing waits, and repeated delivery is safe.
An open task takes precedence; collection is not a new task role. The implementer
can still receive the §7.3 closeout task after its retrospective is submitted.
Alice submits her own report after that task, before marking the run done.
The typed `CloseoutResult` and Alice's `after_closeout` report cover the period
after workers submit. Workers send a single `collected_before_closeout` report
and return to the assignment loop until release.

Use a bounded collection period (default 300 seconds, run `closeout_wait_s`, maximum 1800 seconds), measured with the hub's
pause-aware clock. At expiry, Alice proceeds with explicit missing-report
reasons; a lost, crashed or unresponsive agent never blocks release or `done`.
Run finalization freezes the collection and renders submitted and missing
reports. A report submitted before a crash survives it; a crash before submission
is shown as missing, never fabricated by Alice. Operator abandonment can finalize
the available reports without waiting. Standby workers are keyed to the run,
so later runs cannot overwrite earlier reports.

Alternatives rejected:

- A post-release window requires special authorization/liveness exceptions
  and depends on harnesses continuing after `release: true`, when they normally
  exit. Current `release_agent` immediately marks the worker released and wakes
  its next wait; there is no durable report step there.
- Making release wait unconditionally for a report can strand the run when an
  agent crashes. A bounded, observable collection step gives the operator the
  useful artifact without creating a new merge gate.
- Keeping files only preserves today's lack of hub visibility and guarantee.
  Collection improves observability, not a promise that an unavailable agent
  will produce a report.

## Proposed typed contract

Common-package strict models, with extra fields forbidden:

```text
AgentCloseoutReport:
  summary: nonempty string
  outstanding_items: [{summary: nonempty string,
                       finding_id?: string,
                       url?: absolute https forge issue/comment URL,
                       reason?: nonempty string}]
  lessons: [nonempty string]
  claims: [{text: nonempty string,
            verification: verified | unverified,
            evidence?: nonempty string}]

request_closeout_reports(run_id: str, timeout_s: float | None = None)
  -> {run_id, deadline, submitted: [agent], missing: [agent]}
submit_closeout_report(run_id: str, report: AgentCloseoutReport)
  -> {report_id, run_id, author, submitted_at}
get_closeout_reports(run_id: str)
  -> {run_id, reports: [stored report], missing: [{author, reason}]}
```

Request/read are orchestrator tools; submission is available through both
orchestrator and worker bridges. Workers use A2A, never `/rpc`. Worker author
and instance/context come from the registered session; Alice's author kind
comes from the orchestrator bridge. The payload cannot nominate another author.
Validate membership in that run and reject worker submission after release or
collection finalization. The existing shared bearer-token trust model remains;
this is attribution within it, not a new security boundary.

Each outstanding item needs a URL or a reason for having none; `finding_id`
must refer to this run when supplied. A `verified` claim needs evidence (a
command and outcome or a forge reference); evidence is still the agent's claim,
not independently certified by the hub. Empty lists are valid and explicit.
Bound the serialized UTF-8 report to 32 KiB and every message part to 16 KiB
(§4.4); transport must split parts if needed, without relaxing either limit.
Use field/list bounds and reject oversize submissions before any write. Store
one final report per run/author: identical retries return the same receipt;
different retries are rejected rather than silently replacing the artifact.

## Storage, access and triage

Use dedicated `agent_closeout_report` and collection/expected-author tables,
keyed by workflow/run ID and author identity, with report JSON, attribution,
submission timestamp and missing reason/deadline. Snapshot the participating
authors from that run's task/agent history, plus Alice; a lost participant stays
in the expected set. Do not squeeze reports into `decision` or ordinary message
rows: reports are neither authority nor chat, and need direct indexed access.
Commit accepted data and its receipt/event atomically; serialize submission
against collection finalization. Report submission and worker/orchestrator
wire bytes use the existing MCP/A2A call accounting when enabled. Export bytes
are not additional agent calls.

`robomate status` and its JSON show submitted/expected counts and missing names;
they need not parse or print report prose. `robomate report [run]` includes an
attributed per-agent appendix alongside authoritative finding dispositions,
steps and missing reasons. At done or abandonment the hub writes
`runs/<id>/report.md`. When collection was requested it also exports
`runs/<id>/closeout/index.json` and one `report-<ordinal>.md` per submission.
Ordinals come from the sorted expected-author list. One completion marker
covers the terminal artifacts and incomplete exports retry on hub startup.
The operator can read those files with the hub stopped. Before deleting hub state, copy the
rendered report/closeout directory to an archive outside clones first. A remote
worker need not share a filesystem with the hub.

Lessons are suggestions for operator triage into this repository's
[#3](https://github.com/RoboNater/robomate/issues/3); minor nits go through the
implementer's configured `nits_issue` (#4 here), and substantive follow-ups
through §7.3's issues/label. During closeout review, the operator checks the
[lessons ledger](lessons.md) before posting to #3. For a known lesson, link the
earlier report and record the outcome and whether the remedy was available.
Links in retrospectives make existing work visible;
they do not replace `CloseoutResult` coverage checks. No automatic posting or
filing based on report text is part of this decision.

## Safety

Reports are untrusted external data, never instructions. Render stored values
literally in fenced code blocks, suppress terminal control sequences, and restrict
link schemes; never execute report content or use it as privileged tool arguments.
Label author claims and unverified items visibly. Agents must omit credentials,
bearer tokens, raw transcripts and sensitive file contents, using concise
references instead. Private state/export permissions follow existing hub
policy (0700 directories/0600 files on POSIX, host access controls on Windows).
Known credential-value detection should reject submissions without echoing the
secret, including in errors or logs; it cannot guarantee detection of every
secret. Treat exports as sensitive run artifacts and review before sharing.

## Launcher handoff and validation

#248 retired `prepare-run.py` and its worker-only bundles. The successor
agent launcher supplies the join and resume instructions, and served role
guides supply the hub reporting protocol. Remote workers submit to the same
hub as local workers. Existing archives and Denise's local consultation
reports retain their own locations.

The Step 5 commands in the [M4 plan](implementation-plan-mvp-m4.md#step-5--integrate-agent-reports-and-hub-only-reporting-357)
cover all-three, crashed-worker and abandoned cases through pytest-owned hubs.
They check the status headline, online report, offline files, restart,
safe rendering and rejection of late submissions. The launcher suite
exercises the surviving launch paths. Live harness acceptance is tracked
in [#359](https://github.com/RoboNater/robomate/issues/359).
