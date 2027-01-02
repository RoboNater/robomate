# Agent recovery: join takeover and the launcher

Use this guide after a harness or hub interruption. Agent recovery uses the
same workspace and conversation, and rejoins with `takeover=true` when that
conversation already joined. The optional launcher supplies guarded `resume`
and `ask` commands.

For interactive diagnosis on the hub host, use [Consulting Denise about a
run](../user-guide.md#consulting-denise-about-a-run) and the
[local Denise guide](../denise/guide.md). Denise can open the saved run while
the hub is down. Recovery uses the guarded commands below after the operator
requests it.

## Joined agents

<!-- Join takeover: §5, §7.5. Launcher: M2 Step 10, #247. -->

### Join takeover

A joined agent recovers by joining again under the same name with
`takeover=true` (§5). The new session supersedes the old one at once (its
heartbeats are ignored), and a worker holding a live task gets the task
reattached and returned in the join response, instead of failing it as
`worker_lost`. An orchestrator's takeover fences the old session and releases
its event leases for redelivery after the claimant passes the workspace and
launcher profile check. The hub also applies that check to orchestrator joins
during a live workflow, including after restart. If the hub replies
`takeover refused:`, stop and report the listed mismatches to the operator.
The guide's On resume section reconciles with the forge before acting.
Takeover grants no workflow authority. An escalated or paused workflow stays
as it is.
After joining, the orchestrator calls `get_state`. With no live run and queued
work, she calls `start_workflow()` without a statement. For abandoned work,
she follows the served guide's queue, release and standby instructions.

For a live run with a PR, read the forge independently and reconcile its head,
state and merge commit with the hub's typed results and unacknowledged events.
A moved open head needs re-review. A merged PR can still have a live run while
Alice collects reports or waits for CLOSE-OUT. After verifying the merged head
against the approval, recover the existing collection and task. Reuse committed
results and retry an interrupted report submission with the identical report for
that run. Escalate conflicting evidence with a concrete operator question.

If the hub stopped during terminal export, startup retries the run report and
retrospective files. Check the terminal run and current successor in
`robomate status`, then use `robomate report` for the intended run. A successor
that already activated after `done` retains its own work and questions.

By hand, stop the old harness, start the same harness in the same worktree
(`robomate workspace <agent>` prints it) on the saved conversation if you have
it, and ask it to `join` with its name, role and `takeover=true`. Without the
saved conversation, a fresh conversation can join with takeover too: it gets
the task back, but not the context the old conversation held.

### Starting under the launcher

`scripts/agent-launcher.py` is optional and outside the core (§9.4). Run it
from the hub's checkout, or name the hub with `--hub <name | hub_id | checkout>`:

```sh
uv run --project <robomate checkout> python scripts/agent-launcher.py start alice \
    --role orchestrator --harness claude-code
uv run --project <robomate checkout> python scripts/agent-launcher.py start bob \
    --role implementer --harness codex --model MODEL --effort EFFORT [--allow-unsandboxed]
```

`start` creates or reuses the worktree with `robomate workspace <agent>` (the
operator credential), starts the harness there with a first prompt naming the
join, next step, and turn rule. The launcher writes `sessions/<agent>.jsonl`
(with its `.lock`, and Devin's export) in the hub's state directory. It also
passes an absolute `HUB_TELEMETRY_LOG` path for `sessions/<agent>-bridge.jsonl`
on both start and resume. The harness finds the hub through its static
`robomate mcp` entry and the worktree's binding: there is no rendered config,
prompt file or run directory. An inherited `ROBOMATE_HUB_URL` or
`ROBOMATE_TOKEN*` would override that binding, so the launcher clears them
for every harness it starts. The sandbox grants measured in the
[user guide](../user-guide.md#linux-sandbox-grants) are passed as flags:
Claude Code's sandbox (`--settings` with the forge hosts, a read-deny on
the hub's token directory, and write access to the uv and gh caches) and
Codex's `workspace-write` with network, the linked worktree's own git roots,
and the uv and gh caches. The launcher creates a missing cache directory first
and omits one it cannot create or that is not a directory, so Codex never
receives a missing writable root (#953). Other harnesses get no
grants until M3 measures them (§9.2). On Linux, `start` runs the sandbox
preflight for Claude Code and Codex and refuses to launch on failure; passing
`--allow-unsandboxed` overrides a failure for that one agent only, still runs
the verifier, prints a loud warning that the agent will not run with proper
sandboxing and may not work at all (Claude Code keeps `failIfUnavailable: true`
and may stop at startup), and records `sandbox_check: "overridden"` and
`sandbox_check_failure` on its launch rows. On Linux, Claude Code's
`claude-http-<16 hex>.sock` and `claude-socks-<16 hex>.sock` bridge sockets
limit the `--lane-tmp-dir` entry of the harness's `TMPDIR` to 72 bytes;
`start` refuses a longer one and names its length. The run's permission flags
are those of the run; extra harness words go after `--harness-args`.

The session log is the operator's data, which agents never read. Each launch,
exit, conversation ID, wait and stop is one JSON line carrying the agent,
role, harness, conversation ID, hub ID, workflow ID and the hub's `run_id`;
launch rows add the model, effort and worktree that `resume` and `ask` reuse,
the launcher's own PID (`launcher_pid`), and the harness process name it saw
at launch (`process`). The launcher prints that PID with every launch, for
example `start (claude-code) pid N, conversation pending; launcher pid M`.
Starting an agent on a different harness keeps the earlier harness's log
beside it as `<agent>.<n>.jsonl`.

The launcher writes a session row once it starts the harness. A refusal
before that point can leave the session file absent. The MCP bridge creates
its telemetry file when it starts with `HUB_TELEMETRY_LOG` configured. A
direct harness launch, including one that rejoins with `takeover=true`,
bypasses the launcher session log. To collect bridge telemetry from a direct
launch, set `HUB_TELEMETRY_LOG` in the harness's robomate MCP server environment
to the absolute path of `sessions/<agent>-bridge.jsonl` on the host running
the bridge. A recorded check-in can exist independently of either local file.

The served role guides direct agents to submit team retrospectives to the hub.
When the run finishes or is abandoned, the hub writes the run report and any
requested collection's per-author exports. Use
[`robomate report`](../user-guide.md#reading-a-run-report) to read the appendix
while the hub is running.

### When the harness exits

The launcher supervises the exact conversation
ID (the one it chose for Claude Code, or the one the harness prints), bearer
reads of `hub.info` and `hub.status` pinned to the hub and the workflow it
first sees, and #158 backoff (`--resume-delay-s`, `--resume-max-delay-s`,
`--resume-total-s`, `--resume-series-reset-s`, `--max-resumes`; the defaults
are shared with `start-run.py`). On top of the backoff it carries two loop
guards. #169: runs that last at least `--resume-series-reset-s` and exit
non-zero warn every `--warn-series-resets` (3) and stop automatic resumes
after `--max-series-resets` (6). #1043/#1160: runs that exit non-zero within
`--fast-exit-max-s` (30 s by default) with nothing durable changed on the hub
across the run — the workflow, its open tasks, or this agent's held task and
latest progress note, read from the same pinned `hub.status` reads either way
— are fast exits. They warn every `--warn-fast-exits` (2). The cap is opt-in
via `--max-fast-exits` (0 by default, meaning keep retrying within the
existing backoff and resume time budget); when enabled it stops automatic
resumes after that many. After the warning threshold the launcher raises one
hub operator notice, visible in `robomate status` and `robomate inbox` with
the agent, exit code, last harness error, attempts and next retry time. It
never pauses or escalates the workflow, and it clears when the agent recovers
(a resumed run outlives `--fast-exit-max-s` or makes hub-visible progress) or
when its launcher stops; a clean exit, a slower run, or hub-visible progress
also clears the fast-exit count. With the cap enabled the stop exits the
launcher (9, and 8
for #169) with the manual-resume instructions below, instead of backing off
silently until the resume time budget is spent; 0 disables a guard's warning
or cap. `start-run.py` exposes the fast-exit `warn_fast_exits` and
`max_fast_exits` TOML keys beside its resume bounds.
A run that was already `done` when the launcher started is an earlier run and
is never pinned; a worker released in an earlier run is not treated as
released until its new session is.

Every automatic resume sends one fixed continuation, which carries no state
or decision. Its join instruction matches the conversation (#512): one with
no recorded join is told to call the plain join line, while one that joined is
told to call `join` with its name, role and `takeover=true` for its own seat
only, and to report blocked if that takeover is refused. Then an orchestrator
calls `get_state` and follows On resume, and a worker finishes a reattached
task if there is one or returns to `await_assignment`. The launcher learns
which from the bridge's own `sessions/<agent>-bridge.jsonl` after each child.
Because takeover supersedes a bridge the exited harness left behind and keeps
its task, an automatic resume does not wait for that bridge to become lost, as
a manual resume does. A refused takeover or an unbound bridge
ends the launcher (exit 4) instead of trying the seat again. The launcher
stops on `done` or the worker's release (0), spent resumes (1), an unreadable
or different hub or workflow (3), nothing safe to resume (4), a pause (5), a
long-run failure loop (8), an enabled fast-exit loop cap (9), or
Ctrl-C/SIGINT, SIGHUP or SIGTERM (130), and then names
`agent-launcher.py resume <agent>`. On POSIX a terminal Ctrl-C runs the same
handler as SIGTERM, so the loop records the child's `exit` and the bridge's
`joined` row before the `stop`; the next `resume` therefore needs no
`--confirm-stopped` (#534). Windows keeps the `KeyboardInterrupt` fallback,
which records the child's `exit` row before the stop.

### Per-workflow supervision and the next run

The launcher supervises one workflow (#465, M3 Step 6). It pins the workflow it
first sees, follows it through `done` or a worker's release, then stops with a
message naming a fresh `start` for the next run. `on_done: standby` and a
queued run keep the hub's agent rows joined, but they do not extend
supervision: start each agent again when the next run is active. Those rows
also do not outlive a foreground `scripts/start-run.py`, which stops the hub it
started when the current workflow reaches `done`; under `standby` that stop
strands a worker started by hand under `auto_start = false`, or resumed by hand
after start-run's own launchers exit, unless it is started again with the next
run. start-run warns when a worker row is still `idle` or `busy` as it stops
the hub; keeping the hub past `done` is post-MVP
([#842](https://github.com/RoboNater/robomate/issues/842)). A fresh
`start` always begins a new conversation and sends only the join line, so an
earlier run's conversation, task or kickoff is never adopted. If the hub moves
to the successor workflow while a child still runs (the pinned run finished and
a queued run was activated), the launcher stops for the pinned workflow and
names the successor instead of adopting it. If run A's child is still live and
holding when the hub activates B, the hub can hand B's work to that same
conversation under standby; stop A's launcher (`agent-launcher.py stop
<agent>`) before starting the fresh B launcher, so supervision and the
conversation both belong to the run being worked (the launcher's lock would
refuse a second concurrent launcher anyway). The `robomate status` done line
and the queue reminder say to stop an attached launcher first. `resume`
continues only the pinned conversation and workflow; a different hub or
workflow is refused before any launch, and `--confirm-stopped` or `--force`
never bypass those identity checks. `robomate status` lists a queued run with
the same per-workflow reminder and prints the "not listening" nudge described
under
[an agent that stops working](#an-agent-that-stops-working-but-keeps-running).

### Resuming by hand

```sh
uv run --project "<robomate checkout>" python "<robomate checkout>/scripts/agent-launcher.py" resume bob \
    --hub "<hub checkout>"
```

`resume` takes the harness, role, model, effort and worktree from the newest
launch row; with no saved session it refuses (exit 4) and never replays the
join line over a conversation it does not know. The recovery guards require an exact saved
conversation ID, the same hub, a recorded exit or `--confirm-stopped`, no
surviving recorded PID, a detached predecessor, and pause and open-question
advisories that `--force` overrides. A log written before the workflow
existed takes the workflow from the hub only with #223's evidence. The same
options apply: `--resume-session`, `--hub-id`, `--workflow-id`,
`--stopped-at`, `--confirm-stopped`, `--force`, plus `--allow-unsandboxed` on
Linux. A sandbox override is never inherited from the saved start row: `resume`
re-runs the sandbox preflight for Claude Code and Codex and refuses on failure
unless `--allow-unsandboxed` is passed again explicitly. On Linux,
`--lane-tmp-dir` replaces a saved lane tmp directory that is too long for
Claude Code's bridge sockets (72 bytes); the new directory is used, checked
and recorded for later resumes. A new run avoids the limit by setting
`start-run.py`'s opt-in `lane_tmp_root` key
([user guide](../user-guide.md#scripted-run-start)). What recovery captured is
kept for the operator in `sessions/<agent>-resume.md`; the agent receives
only the fixed continuation, never a path into the hub's state. After the
first launch, supervision continues with a fresh backoff budget.

### Stopping by hand

```sh
uv run --project <robomate checkout> python scripts/agent-launcher.py stop bob
```

`stop` is local process control with the same `--hub` / `--sessions-dir`
selection as `resume` and `ask`; it never calls the hub and changes no
workflow or agent state. When a launcher is attached (its OS lock is held),
`stop` sends it SIGTERM, waits boundedly for the launcher's `stop` row, and
reports the rows written. On POSIX the launcher exits 130 through its normal
interrupt path, so the log gains the child's `exit` before the `stop`. When
an owned POSIX harness exits, the launcher cleans up descendants in its private
process group. On Linux, the headless launcher also adopts orphaned harness
descendants as a child subreaper. It kills and reaps them before recording the
exit or starting another attempt, even when the harness exits on its own and
its descendants have entered separate sessions. Interactive harnesses get a
private controlling terminal. The
launcher relays terminal input and output and keeps the operator terminal's
foreground group in place. Before signalling a live leader's group on POSIX, the stop
path also walks parent links from the harness PID to capture descendants that
moved into their own session or process group (such as `setsid` tool shells),
walks again after the group kill, and sends `SIGKILL` to each remaining
descendant only after re-checking its process identity to guard against PID
reuse. An orphan `stop` checks that the live harness matches the recorded
process name and start identity (when recorded) and still leads the recorded
group and session before sending immediate SIGKILL to the group. On Linux,
when the leader has exited, a surviving member must still be in that group
and session and carry the recorded launch marker in its procfs environment.
With surviving members and no such evidence, `stop` refuses group cleanup and
writes no exit row.
An older row without a group sends SIGTERM to its verified PID, with SIGKILL
after a grace period if needed.

On Windows, harnesses start suspended, enter a per-launch job, and then run.
The job includes descendants of wrappers such as npm's `.cmd` scripts.
The launcher closes the job on exit, which kills remaining job members.
An attached `stop` terminates the launcher because Windows has no console-safe
per-process SIGTERM. It then checks the named job, which can be stopped even
if its root PID is gone. If the job already closed, `stop` reports that and
fills in the missing exit row. A launch recorded before job support instead uses
`taskkill /T /F` against its verified live root PID. If the containing
Windows job forbids nesting, the harness launch fails before it runs.

Exit rows record the process group, job name, or root PID used for cleanup.
Orphan `stop` marks its exit row `"stopped_by": "agent-launcher stop"`.
Each headless launch row records the offset
where that child's bridge telemetry starts, so `stop` reads only the rows its
own launch appended: when they contain a successful `join` tool call it writes
the launch's `joined` row before the `exit` row, and a following resume keeps
the bounded takeover continuation (#571). An older launch row without that
offset gets no `joined` row, because its telemetry cannot be told apart from
another launch's; the resume then sends the plain join line. If there is no
running recorded PID, process group or job to check, `stop` reports that. A live PID may
have been reused if its name changed or the launch row has no process
identity. `stop` reports this and exits 4 without signalling the PID. #176
tracks a stronger creation identity.

After `stop` or Ctrl-C, a following `resume` passes the recorded-exit guard
without `--confirm-stopped`. Keep `--confirm-stopped` for real unknowns: a
SIGKILLed launcher with no stop afterwards, a host crash where the harness is
gone too, or a log written before this change. A stop never changes hub state
or replaces the stopped supervisor. Run `start` again for the next workflow
and use `resume` only inside the same one.

### Asking an agent

```sh
uv run --project <robomate checkout> python scripts/agent-launcher.py ask bob [ID] [--fork] [--allow-unsandboxed]
```

`ask` opens the newest saved conversation (or the given exact ID)
interactively in its worktree with its hub tools switched off, and needs no
hub and changes no run file: Claude Code with `--strict-mcp-config` and no
MCP config, Codex with `mcp_servers.robomate.enabled=false`, OpenCode through
`OPENCODE_CONFIG_CONTENT`. AntiGravity and Devin have no tested per-launch
switch for it, so `ask` refuses them rather than leave the hub tools live;
reopen the conversation by hand with the robomate server absent from a
separate profile (see the [adapter matrix](#adapter-matrix)).

Claude Code `ask` enables the shell sandbox with the launcher's forge and
cache grants and disables unsandboxed command retries. The launcher uses
offline hub metadata to deny reads of the token directory in sandboxed
commands and in Claude's file tools. The shell sandbox allows reads by
default, so the closeout folder, manifest, hub log and agent logs need no
additional grant. If the token shares a directory with the evidence, as in
legacy `.robomate/` state, the deny covers the token file alone. Native
Windows sandbox availability varies. If the token path cannot be determined,
Claude Code `ask` refuses to launch. Use `--hub` to select the local hub or
pass `--sessions-dir` and `--token-file` for a detached session log.

Codex `ask` uses the launcher's workspace-write roots and network grant, with
no launcher-enforced token read deny in that mode. OpenCode `ask` uses
interactive tool permissions and prints a warning about the absence of a
launcher sandbox and token read deny. See the [hub token controls by
harness](../user-guide.md#hub-token-controls-by-harness).

On Linux, `ask` runs the same Claude Code and Codex sandbox preflight as
`start` and `resume`. `--allow-unsandboxed` lets this invocation continue
after a failed check and prints the failure and a warning. Under that
override Claude Code may start if its sandbox is unavailable. The launcher
keeps the sandbox settings and hub tools stay off. The override leaves no
record in the run files.

### Interactive starts and resumes

`--interactive` (#222) on `start` or `resume` runs the harness in the
terminal with no automatic resume, and still records its start and exit in
the session log. Interactive launches use the run's permission flags;
`--safe-mode` restores the harness's prompting defaults, and the launcher
prints the mode and extra words first (#335). Claude Code, Codex and OpenCode
get the join line as their initial prompt; for AntiGravity and Devin the
launcher prints it for you to type. An interactive `resume` applies the same
guards, opens the conversation, and prints the continuation to send.

An interactive harness owns the terminal, so its output cannot be read for a
conversation ID. The ID is exact for Claude Code, which takes the one the
launcher chooses. For Codex, the launcher looks after the session in Codex's
own session store (`$CODEX_HOME/sessions`) for the single rollout that the
session created: files that existed before the launch never count, even if
appended to meanwhile, and the rollout's `session_meta` line must name the
same ID and this worktree. It records that ID as a `conversation` row.
Elsewhere, and whenever that lookup finds no single candidate, the launcher
says so before and after the session and names the remedy: find the exact ID
in the harness's own session list (`codex resume`, `opencode session list`)
and pass it to `resume <agent> --resume-session ID`, which records it with
`conversation_source: operator` before the usual guards, or to
`ask <agent> ID`. Recovery refuses to guess an ID, and never uses `--last` or
`--continue`.

### The run's agent log

A headless `resume` also appends what it and its harness print to the run's
`logs/<agent>.log`, so a hand recovery leaves no gap in the log the
agent-log viewer and Denise read. It uses
the log directory the run's Denise settings record
(`runs/<run_id>/denise/settings.json`); when none is recorded it makes no copy
and says so, and `--log-file PATH` appends to `PATH` instead (`start-run.py`
prints that fallback in its resume hint). Appends are whole lines under a
sibling `<agent>.log.lock`, so they stay safe while `start-run.py`'s launcher
still has the same file open in append mode, on Windows as well as POSIX. If
the log cannot be opened or written, the launcher warns and the resume
continues. The interactive harness stays attached to its terminal on both
Windows and POSIX. Standard-run interactive start commands pass
`--launcher-log PATH` to append launcher diagnostics such as startup refusals
and exit codes to the same `<agent>.log`. Use the same option for a standalone
`start` when you want those diagnostics saved. Interactive resumes and `ask`
show their terminal output without a launcher log copy. A shell or external
launcher that redirects stdout and stderr can produce separate
`<agent>.out.log` and `<agent>.err.log` files.

### Adapter matrix

The joined launcher's contract per harness (#465, M3 Step 6). The `ADAPTERS`
table in `agent-launcher.py` is the checked source; `test_agent_launcher.py`
compares it with each code path. An interactive start for Claude Code, Codex or
OpenCode carries the join line as its first prompt, and a continuation on
resume. For AntiGravity and Devin the launcher prints the line for you to type.

| Harness | Interactive start / resume | Exact-ID capture, or fallback | Hub-free `ask` |
|---|---|---|---|
| Claude Code | Join or continuation is the first prompt; resume opens the exact UUID | The launcher chooses the exact UUID for a new conversation | Supported: `--strict-mcp-config` with no MCP config |
| Codex | Join or continuation is the first prompt; resume opens the exact ID | This launch's new rollout under `CODEX_HOME/sessions`; otherwise the operator's exact ID | Supported: `-c mcp_servers.robomate.enabled=false` |
| OpenCode | Join or continuation is the first prompt; resume opens the exact session | No automatic capture; supply the ID from `opencode session list` | Supported: the robomate server is disabled in `OPENCODE_CONFIG_CONTENT` (2.x proof; 1.x `mcp.robomate` off). **OpenCode 1.x is deprecated:** kept in the code but not tested, not fixed, and not covered by acceptance runs; use 2.x — see [OpenCode version support](../user-guide.md#opencode-version-support), [#518](https://github.com/RoboNater/robomate/issues/518). |
| AntiGravity | Start prints the join line; resume opens `--conversation ID` | No automatic capture; supply the ID from the harness's session list | **Refused:** no tested per-launch switch disables the effective robomate MCP entry. Reopen the conversation by hand with that server absent from a separate profile/home. |
| Devin CLI | Start prints the join line; resume opens `--resume ID` | The one session this launch adds to `devin list` for the worktree, recorded while a headless turn runs and after an interactive session ends; a headless launch also reads its ATIF export (`--export`), which Devin writes only when a turn ends. Otherwise the operator's exact ID | **Refused:** same limit and separate-profile remedy as AntiGravity. |
| Cline, Devin Local | No launcher adapter: hand-start in the worktree and paste the join or continuation | Use the original IDE conversation | No launcher adapter |

Without automatic capture, `resume <agent> --resume-session ID` records the
operator's exact ID with `conversation_source: operator` before the usual
guards, and `ask <agent> ID` opens it without the hub. Never use `--last` or
`--continue`: they may pick another agent's conversation.

### Remote hosts

For Denise, run `agent-launcher.py doctor` on the hub host and add
`--remote-worker AGENT=HOST` for each known worker host. The consultation marks
remote session and process evidence unavailable there. Use the worker-side
credentials and session directory below to perform guarded resume on the
verified worker host.

On a host without the hub, create the clone with
`robomate workspace <agent> --clone <path> --hub-url <url> --token-file <file>`
(§6), then pass the same hub details, a local sessions directory and the clone:

```sh
uv run --project <robomate checkout> python scripts/agent-launcher.py start bob \
    --role implementer --harness claude-code --hub-url <url> --token-file <file> \
    --sessions-dir <dir> --workdir <clone>
```

`resume` on that host takes `--hub-url`, `--token-file` and `--sessions-dir`.
A clone has no hub binding, so the launcher hands its bridge the same
selection through `ROBOMATE_HUB_URL` and `ROBOMATE_TOKEN_FILE` and clears any
inherited `ROBOMATE_TOKEN`. For `ask`, pass `--sessions-dir` and, with Claude
Code, `--token-file`. `ask` uses the token path for its deny rule and clears
the hub-selection environment before launching the interactive session.

### Denise's doctor entry

```sh
uv run --locked python scripts/agent-launcher.py doctor \
    [--hub /path/to/hub-checkout] [--run RUN_ID] [--harness codex]
```

`--hub`, `--run` and `--harness` are all optional:

- **Hub and run:** when started inside `<state>/runs/<run_id>/` (including
  `denise/workspace`), both the hub (`hub.json`) and run are inferred from that
  path and conflicting `--hub` or `--run` flags are refused. Otherwise `--hub`
  defaults to the current git checkout, and `--run` defaults to the hub's only
  run or its only unfinished run (printing the choice and reason, or listing
  runs when ambiguous).
- **Harness, model, effort and clean login:** explicit flags override the
  effective settings saved in `runs/<run_id>/denise/settings.json` (switching
  `--harness` drops inherited model and effort); if no settings are saved,
  `--harness` is required.

The doctor reads the hub's state location, `runs/<run_id>/manifest.json`, and
local session logs and opens an interactive consultation in `denise/workspace`.
Each consultation writes `context.json` and `startup.md` under
`denise/consultations/<id>/` and a matching `denise/reports/<id>.md`.
Use `--target` for a separate affected checkout. See the
[doctor harness table](../user-guide.md#consulting-denise-about-a-run) for
login and directory access and the [local guide](../denise/guide.md) for
MCP isolation and decisions during recovery.

### Post-run review

Use `post_run_mode = "auto"` in the [scripted run config](../user-guide.md#scripted-run-start)
or pass `--post-run-mode auto` to have `start-run.py` request the review.
The default is `off`. `post_run_mode = "interactive"` runs the same headless
review and then opens `ask post-run` for the reviewer follow-up in the same
terminal; Ctrl-C at that prompt leaves the saved report and prints the command
to reopen the follow-up later. The review runs in the foreground after the
team launchers exit and `start-run.py` stops the hub it started. With
`auto_start = false`, `start-run.py` did not start the launchers, so post-run
waits up to `post_run_launcher_wait_s` seconds (default `120`) for their
launcher locks to clear before starting the review; `0` refuses at once.
`start-run.py` logs when that wait is in use and writes the same
`--launcher-wait-s` into the editable retry script. Ctrl-C during the review
skips it. A reused hub is left running, and an escalated workflow or another
pending workflow at shutdown also skips the review. Every post-run failure or
skip writes `<run_dir>/launch/post-run.ps1` plus its `.cmd` wrapper (or
`post-run.sh` on POSIX / `launch_scripts = "bash"`) and prints the short command
to run it after the hub stops and the selected workflow is done or abandoned.
The script reproduces `start-run.py`'s own post-run call with the same argv,
`cwd = <checkout>`, and environment without `ROBOMATE_HUB_URL` or
`ROBOMATE_TOKEN*`; edit one argument per line to change it, and extra script
arguments are appended. `launch/README.txt` lists one line per script; a later
start-run keeps an edited script as `<file>.bak` and says so. The full command
is also recorded in `logs/start-run.log`.

For a manual review, run this after the workflow is done or abandoned and the team launchers
have exited. The hub can be stopped. Use the hub checkout or the selected run
directory, with the same `--hub` and `--run` selection as `doctor`.

```sh
uv run --locked --project /path/to/robomate python /path/to/robomate/scripts/agent-launcher.py \
    post-run --hub /path/to/hub-checkout --run RUN_ID
```

When run by hand, post-run refuses at once if a team launcher still holds its
lock. Pass `--launcher-wait-s SECONDS` to wait up to that long instead: it
polls the locks every ~2 s, prints the agents still holding a lock on the first
poll and about every 15 s (for example `post-run: waiting for charlie, alice
to exit (12 s of 120 s)`), and starts the review as soon as every lock clears.
At the deadline it refuses with the same lock message and exit code 2.
Ctrl-C during the wait exits 130 with the same retry guidance.

The default uses Charlie's recorded conversation for this run. Use
`--agent alice` or `--agent bob` to choose another saved conversation. Use
`--agent fresh` to start a new conversation. A fresh review defaults to
Charlie's harness when it is Claude Code or Codex, and otherwise uses Claude
Code. It inherits Charlie's model and effort when the harness matches and
supports those settings. Use `--harness`, `--model`, and `--effort` to override
fresh settings. MCP is disabled and the launch strips hub and agent environment
variables. Forge reads use the operator's existing login. Propose-only forge
use is a **prompt instruction**. Forge credential scopes remain in effect.

| Harness | Post-run shell isolation |
| --- | --- |
| Claude Code on Linux, macOS or WSL2 | Requires restricted mode (2.1.248 or newer) and a working shell sandbox. The sandbox denies reads of the hub token and database, denies writes to the checkout and run state, and grants network access to the forge hosts. |
| Codex | Available by default for saved and fresh reviews. Uses a read-only shell sandbox and enables networking for forge reads through a Codex permission profile. On native Windows the launcher selects the unelevated sandbox backend. The launcher warns that the review has no per-path `denyRead` for the hub token directory or `hub.db`. |
| OpenCode or Claude Code on native Windows | Requires explicit `--allow-unsandboxed`. The launcher warns that OS-level shell read/write sandboxing is absent. |
| AntiGravity or Devin | Use `--agent fresh --harness codex` or choose another supported harness. |

For Claude Code, the launcher adds the listed run evidence directories to its
working directories with `--add-dir`, never the token directory or an ancestor
of it. In the legacy layout where the token file shares the state directory, a
top-level `<state>/hub.log` stays outside the working directories rather than
exposing the state directory. The sandbox `denyRead` (token and `hub.db*`) and
`denyWrite` rules remain in force inside the added directories, including an
external sessions directory.

Codex needs named permission profiles and startup configuration probing. If
managed settings would substitute a different security policy, the launcher
refuses the review before starting Codex. On native Windows (Python 3.12.4+),
`token/` (and any legacy shared `.robomate/` state/token directory) keeps
`mode=0o700` so its protected `OWNER RIGHTS` DACL blocks Codex's unelevated
restricted-token sandbox from reading the bearer token. In the modern layout
where `state/` and `token/` are separate directories, `state/` and its evidence
subdirectories (`runs/`, `runs/<run_id>/closeout/`, `runs/<run_id>/post-run/`,
`logs/`, and `sessions/`) preserve inherited NTFS ACLs via `agent_dir_mode()`
while remaining `0o700` on POSIX, so Codex's `read-only` sandbox can read
exported run evidence while keeping writes blocked. Because `hub.db*` lives
directly inside `state/`, on native Windows it inherits `state/`'s NTFS ACL
rather than a `0o700` protected DACL, matching the launcher's existing warning
that Codex post-run has no per-path `denyRead` for `hub.db`. Existing Windows
hubs whose `state/` directory was created before this change keep their
protected `D:P` `OWNER RIGHTS` DACL (`create_hub_dirs` does not rewrite ACLs on
existing directories). Apply this repair to the modern layout only, where
`state/` and `token/` are separate sibling directories
(`<worktree_root>/<hub>/state/` and `<worktree_root>/<hub>/token/`, with the
token file in `token/`): repair such a hub without touching `token/` by
resetting inherited ACLs on `state/` only (`icacls <state_dir> /reset /T`). Do
not run that reset when `state/` is also the token directory — the legacy
shared `.robomate/` layout, where the state directory is the owning checkout's
`.robomate/` and the token file sits directly inside it
(`token_file.parent == state_dir`) — because it would strip the token's
protected private DACL. Tell the two layouts apart by where the token file
lives: directly inside the legacy `.robomate/` state directory for the shared
state/token layout, or in the separate sibling `token/` directory for the modern
layout.

For automatic reviews, set `post_run_allow_unsandboxed = true` or pass
`--post-run-allow-unsandboxed` when you intend to use OpenCode or native
Windows Claude Code. In `auto` and `interactive` modes, startup validates the
selected saved or fresh reviewer's effective harness before launching the team.

Use `--lessons-issue`, `--nits-issue`, or `--live-validation-issue` with an issue
reference to include those checks. Empty settings omit their sections. The
[default template](../../guides/post-run-prompt.md) lists the placeholders
available to a UTF-8 `--prompt-file` override. Use `$$` for a literal dollar
sign. The override supplies the prompt, including any instructions it needs.

The launcher prints its outcome and the report path. The first review saves
`report.md`, `prompt.md` and `record.json` under
`<state>/runs/<run_id>/post-run/`. Each rerun saves its own files in a
`rerun-*` subdirectory. In `record.json`, `isolation` is `strict` for Claude
Code with its shell sandbox, `read-only` for Codex, or `unsandboxed` for an
explicit opt-in. `unsandboxed_override` is true when the launch used that
opt-in. `sandbox_check` records the result when the Linux sandbox preflight
runs. `denied_tool_calls` counts permission denials from the Claude Code
result event, and `denied_commands` lists the shell commands included in
those denials. A review with a final report and any denials records
`completed_with_denials` and exits 0. Any recorded denials also produce a
stdout warning, including during an automatic review.

`record.json` also records `harness`, `model`, `effort`, `workdir` and the
review's `conversation_id` with a `conversation_source`: `saved` for the
conversation a saved review resumed, `launcher` for the exact new session the
launcher chose for a fresh Claude Code review, or `harness` when the harness
printed its own ID (a Codex `thread.started`, an OpenCode `sessionID`, or a
Claude Code init or result event). Codex and OpenCode fresh reviews are
persisted, not ephemeral, so that ID can be reopened. When a harness prints no
ID, `conversation_id` is `null` and `conversation_note` says why and how to
find it.

### Following up with a review

```sh
uv run --locked --project /path/to/robomate python /path/to/robomate/scripts/agent-launcher.py \
    ask post-run --hub /path/to/hub-checkout --run RUN_ID [--fork] [--allow-unsandboxed]
```

`ask post-run` reads the run's `post-run/record.json` and opens the recorded
conversation on the existing `ask` path: its hub tools are off, the review
harness's sandbox and token-directory deny are kept, and a review recorded
with `unsandboxed_override` (or `isolation: "unsandboxed"`) launches with the
same opt-in without passing the flag again. The follow-up has the forge access
the review had, so this is where the operator asks the reviewer to file the
issues it proposed; the review itself stayed report-only. It selects the hub
and run like `doctor` and `post-run` (from inside the run directory, or with
`--hub` and `--run`), and needs no running hub.

It refuses with a next step when there is no record (run `post-run` first),
when the record has no conversation ID (rerun `post-run`, or ask the recorded
agent with `ask <agent> <ID>`), when the harness has no tested launch with its
hub tools off (use `--agent fresh --harness claude` or `codex` for the review),
or when the recorded ID is not an exact ID for its harness. `--fork` keeps the
review transcript, with the same OpenCode 2.x limit as `ask <agent> --fork`.
The first review's `record.json` is used; a rerun under `post-run/rerun-*` is
not read by this command.

Claude Code gets explicit Bash permissions for the exported run artifacts,
the Git ledger and remote-head commands in the prompt, and the GitHub CLI
issue, PR and check reads (`gh issue view`, `gh issue list`, `gh search
issues`, `gh pr view`, `gh pr checks`, `gh pr diff` and `gh run view`).
`gh issue view --json title,body,comments` provides the GraphQL `isMinimized`
field for the live validation issue.

The default limit is one hour. Set `--timeout-s` to a
different limit in seconds. At the limit the launcher stops the harness,
saves available report text with an incomplete heading, and exits 124.
Exit 0 means a complete report, 1 means the harness failed to produce a final
report, 2 means the launcher refused the request, and 130 means it was
interrupted. An automatic review preserves the original `start-run.py`
exit code. In `interactive` mode a successful review then opens the
`ask post-run` follow-up in the same terminal; Ctrl-C at that prompt leaves
the report in place and writes/prints the `launch/follow-up` script (`.ps1` +
`.cmd` on Windows, `.sh` on POSIX or `launch_scripts = "bash"`) that
reproduces the follow-up call. The launcher output remains visible, including
the report path when available and refusals such as a standby launcher still
holding its lock. For a failed, refused or timed-out review, `start-run.py`
writes and prints the path of the `launch/post-run` script with the same review
settings and does not open the follow-up. The full command stays in each
script and in `logs/start-run.log`; `launch/README.txt` lists one line per
generated script.

### Limits

- Supervision is per workflow (#465, M3 Step 6). `on_done: standby` and a queued
  run keep hub rows, but each next run needs a fresh `start`; an earlier run's
  conversation is never reused as its supervisor. A foreground `start-run.py`
  stops the hub it started at `done` and warns when a worker row is still
  joined, so standby workers it did not launch itself need a fresh start with
  the next run; keeping the hub up is post-MVP
  ([#842](https://github.com/RoboNater/robomate/issues/842)). There is no persistent
  cross-run supervision and no `robomate supervisor` subcommand in the MVP
  (§9.4).
- Interactive capture and hub-free `ask` follow the [adapter
  matrix](#adapter-matrix); AntiGravity and Devin keep an explicit ask refusal
  until a tested per-launch MCP-off switch exists.
- Grants for OpenCode, AntiGravity and Devin, and all grants on Windows and
  macOS, are not measured; M3's `robomate certify` measures them.
- Codex `-c` values through a Windows npm `.cmd` shim were checked on native
  Windows build 10.0.26300 with npm Codex CLI 0.172.0 and Node 24.16.0. A
  recorder copy of the installed `codex.cmd` preserved exact argv from Python
  through PowerShell 7.6.10 and Git Bash, including a structured
  writable-roots list with spaces, an apostrophe and literal double quotes.
  Codex invoked directly through the shim under PowerShell 7.6.10, with the
  launcher's structured writable-root argument, showed the extra root in
  `/status`, allowed writes in the working directory and that root, denied a
  write outside them under both `--approve-for-me` and workspace-write with
  `-a on-request`, and displayed the approval prompt for a safe-mode
  escalation request. Through `scripts/agent-launcher.py start --harness codex
  --interactive`, PowerShell 7.6.10 with run permissions and Git Bash 5.2.37
  with `--safe-mode` reached the shim: Codex `/status` showed **Approve for me**
  and **Ask for approval** respectively, writes in Bob's worktree and both
  extra roots succeeded, a write outside the roots returned `PermissionError`,
  and safe mode prompted before an outside write. These are the tested
  combinations; other Codex, Node, Windows and shell versions, harnesses and
  launcher entry points were not covered. The quote loss in #287 was in the
  retired OpenCode PowerShell 5.1 scripts, which #248 removed; it did not occur
  on this Codex path.
- Fake-harness tests cover the launcher; live kills on each harness and the
  doctor's real grants are operator evidence.

The scripted recovery checks run with
`uv run --locked pytest tests/test_resume.py tests/test_agent_launcher.py`.
The first suite composes the durable recovery paths and kills a pytest-owned
HTTP hub. The launcher suite exercises the current `scripts/agent-launcher.py
resume` entry with fake harnesses. The developer mock drivers are
`dev/fakes/mock-alice.py` and `dev/fakes/mock-worker.py`. In-process standby
grace uses its own clock checks and is covered separately.

## An agent that stops working but keeps running

<!-- Stall detection: #144. -->

The bridge heartbeat proves only that `robomate mcp` is running. A harness
whose model is rate-limited or hung, or that ended its turn without exiting,
keeps it running. The hub therefore tracks substantive hub calls, task
progress and held calls separately, and `robomate status` marks an agent
`STALLED` when, for longer than the workflow policy's `stall_after_min`
(default 20 minutes):

- it made no substantive hub call and holds none (`no_hub_call`);
- a worker's assigned task has had no message, progress, question or result
  since its assignment (`no_task_progress`);
- an event for Alice has never been delivered (`event_backlog`).

Set `stall_after_min` in the run TOML's `[policy]`, in the configuration
layers, or for one submission with
`robomate submit statement.md --policy stall_after_min=30`.

An omitted `stall_action_after_min` derives `stall_after_min + 10` for new
runs (#924); set it explicitly to a finite number greater than
`stall_after_min` in the same configuration (or `--policy
stall_action_after_min=60`), or to `0` to disable it. Each reason
must independently reach the second threshold.

The second threshold opens one durable operator question per worker or
orchestrator episode, escalates the workflow, and sends Alice a `stall_action`
event with the question, agent instance, task, reasons and ages. Alice checks
PR comments, agent state and the manual recovery guidance. This never stops
or restarts a process, changes task ownership, shortens a lease or grants
authority. When the agent recovers (`cleared_reason: recovered`), the hub
withdraws its own unanswered
question and notifies Alice again; it preserves operator answers and unrelated
questions. Loss, release, removal, replacement and workflow changes leave the
question open for the operator because they do not confirm recovery. Withdrawal grants no
authority and does not automatically resume the workflow. Alice follows the
normal escalation resolution checks. Episode/question/event writes are atomic
and the durable episode link prevents duplicate actions across sweeps/restarts.

Each line names the ages, the bridge heartbeat's age, and the task or event
IDs. `robomate status --json` carries the same under each agent's `activity`
and `orchestrator_activity`; `scripts/hub-report.py` lists every stall episode.

`status` also shows an agent's last hub call, last progress
(`HH:MM:SS (N m ago)`) and the path of its harness session log
(`sessions/<agent>.jsonl` in the hub's state directory) below its line while
the agent is still healthy, and the headline's `--activity` view condenses one
line per agent for `watch`. Use the log path to read the harness's own log
before acting; a long non-hub command still explains a silence without being a
provider fault, and the stall evidence keeps its own wording.

Before `STALLED`, a live agent with no task, no hold and no substantive hub
call for the hub's `idle_after_s` (120 s) is **not listening**: its harness
ended the turn. `robomate status` prints that agent's last hub call and the
remedy: send `Continue.` in the live session, or, when its CLI already exited,
resume the exact saved conversation with `agent-launcher.py resume <agent>`
(takeover only for a conversation with a recorded join). A healthy hold, an
open task, a released agent, a lost bridge, a paused or escalated workflow and
a done or queued run print their own line instead, so a worker stalled with
open work keeps its stall evidence rather than showing a nudge. The hint is an
operator prompt; it grants no task or workflow authority and changes no state.
A held `await_assignment`, `ask_orchestrator` or `wait_for_event` is never a stall,
however long the waiting goes on; an open operator question is not by itself
an exemption, because Alice should be holding `wait_for_event` for its answer.
A long non-hub command (a test suite, a CI watch) can also trigger the
warning: it is not proof of a provider fault. `lost` is different: the
heartbeat itself stopped (`HUB_LOST_AFTER_S`, 180 s). The first stall changes nothing:
no task fails, nothing is reassigned, and no process is stopped. A worker's
stall reaches Alice as one `agent_stalled` event per episode; Alice's own
stall reaches only you, through status and the report. Stall assessment covers
live workflows and joined workers. A paused workflow suspends the check, and
resuming it restarts every clock.

The orchestrator line keeps Alice's activity and her bridge apart (#95), for
example `Orchestrator: alice  finished  last call 22m 0s ago
(set_workflow_status)  (bridge connected, workflow done)`. Her state is
`finished` once the workflow is done or abandoned, which is her end-of-run state, as
`released` is a worker's; `paused` while it is paused; `waiting in <call>`
while a call of hers is held; `active` within two minutes of her last call;
otherwise `idle`, with the open-task count when there is work. The bridge is
`connected` when the hub heard from it, heartbeats included, within 90 s. A
heartbeat never counts as a call, so a finished run's idle Alice no longer
looks freshly seen. Her last call is kept in the database, so after a hub
restart status still shows it, marked `before hub restart`; it only informs
the display, and the stall check still measures silence from the new hub's
start. `--json` adds `state`, `bridge`, `bridge_age_s`, `last_call_at`,
`last_call_actor` and `last_call_restored` to `orchestrator_activity` and
leaves `orchestrator.last_seen`, which is bridge liveness, as it was.

A hub restart also resets what status can call plainly alive (#785). Status
reports `not heard from since restart` for an agent this hub process has not
heard from: a worker with no call in this process and a heartbeat older than
its start, or Alice when her bridge is not connected. The additive per-agent
`heard_since_start` carries the same signal in `--json`. The stored `alive`
lifecycle, the lost rules and the sweep are unchanged; restart reconciliation
is still #18.

The threshold relates to the other limits like this: `HUB_LOST_AFTER_S` (180 s)
catches a bridge that stopped; `stall_after_min` catches a live bridge whose
harness stopped working; `max_task_lease_min` (120 minutes) caps one task
however busy its worker is. Calls and holds are held in memory: a restarted
hub knows no holds and measures silence and event backlog from its own start,
so it reports `no_hub_call` or `event_backlog` no sooner than one threshold
after a restart. Task progress is durable (the task's messages), so a task
already stale reports `no_task_progress` at once; an episode that still holds
continues without a second event.

For a stalled agent, read its harness's own log before acting. **OpenCode on a
provider rate limit** neither retries nor exits: `opencode run` idles with its
last assistant message unfinished, and its log
(`~/.local/share/opencode/log/opencode.log`) records `AI_APICallError: Rate
limit exceeded`. A resume can hit the same limit at once (#144's run
`la005-issue-132`). Wait for the limit to clear, stop that `opencode` process,
and resume its conversation; under the launcher, stopping the agent's `opencode`
child triggers automatic recovery, subject to predecessor and backoff limits.

## Stopping a resumed OpenCode run

A resumed `opencode run` may never exit on its own after the agent's final
message, even with the workflow `done` and no pending tool call: the process
idles indefinitely while still holding its MCP bridge, whose heartbeat keeps
`robomate status` showing a live orchestrator. The suspected cause is an
upstream `opencode run` lifecycle bug (the session loop failing to treat the
final response as terminal, as in publicly reported `opencode run` hangs after
the last tool call) — that mechanism is unconfirmed. What is established is
only that the workflow state in the database is already final, so on current
evidence this is an idle harness process, not a hub defect. Once `get_state`
(or `robomate status --json`) shows the workflow `done` and the agent was
released, stop the leftover `opencode run` with Ctrl-C or a targeted signal
and confirm the process exits.
If it recurs, record the `opencode --version`, model/provider, and a
`--print-logs --log-level DEBUG` capture for an upstream report; do not leave
the idle process running as if the workflow were still active (#94).

The CLI up/down test covers hub identity and port reuse.
`tests/test_orchestrator_bridge.py` covers an active task, pending question
retry and event redelivery. `tests/test_agent_launcher.py` covers the
launcher, including guarded resume, `ask`, interactive launch and doctor.
The live doctor evidence covers the operator's separate tooling checkout,
recovering a stopped hub and a remote-worker resume.
[M7 operator acceptance](../evidence/m7-20261127.md#guidance-for-248)
