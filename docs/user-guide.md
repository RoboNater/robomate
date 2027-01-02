# Run robomate on a repository

Robomate coordinates three agent roles through a local HTTP hub. Alice runs the workflow, Bob implements, and Charlie reviews independently in a separate worktree. GitHub or GitLab holds the code, review discussion and checks. The hub keeps the statement, assignments, typed results and decisions so that work can continue after a restart.

## Requirements

- Python 3.12+, uv 0.12.18 or later, and `git`.
- An authenticated `gh` or `glab` CLI with access to the target repository.
- A target checkout with an origin and a known default branch. In a fresh checkout, run `git fetch origin` and `git remote set-head origin --auto` if `origin/HEAD` is missing.
- A supported harness for each agent. Set up one static, user-level MCP entry per harness.

## Install robomate as a tool

Run one command, the same on POSIX and Windows:

```sh
uv run --no-project https://raw.githubusercontent.com/RoboNater/robomate/main/scripts/install-tool.py
```

The script selects the highest final `vX.Y.Z` tag by number, ignoring release
candidates. Until a final tag exists it announces that it will install `main`.
It prints the chosen ref and full commit and verifies the result. Run
`robomate --version` anywhere to see the version and commit when known.

Append `--ref main` for the newest code, or `--ref <sha|branch|tag>` for a
full commit SHA, branch or tag. Use `--repository <url|path>` for a fork.
From a checkout, run `uv run --no-project scripts/install-tool.py`. The URL
above always fetches the script from `main`, so it must continue to install
older releases.

Without `--ref`, the installer leaves a newer installation unchanged. It also
stops if it cannot verify that the installed version is no higher and the
installed commit is the target or its ancestor. A build from `main` can be
ahead even at the same version. Choose `--ref main` to stay current or, for
example, `--ref v0.2.0` to move explicitly to that release.

**Before downgrading**, stop hubs and agents and back up hub state. The
installer changes only the tool. It never rolls back a hub database. If newer
code has upgraded the schema beyond what the older hub supports, that hub
refuses to start. Reinstall the compatible newer code or restore a matching
pre-upgrade backup while stopped. Restoring loses changes since the backup.

The script exports the revision's locked runtime pins and applies them to the
tool environment, so the installed versions are the ones the dependency license
audit covers. It excludes pywin32 on every platform: the compatibility package
supplies MCP's job object calls without the pywin32 payload. Every install is
staged in a temporary directory and verified there before the existing tool is
touched, and the script never passes `--force`. A staged failure, including a
build failure, leaves the existing install unchanged; a failure while replacing
the real install is reported so you can stop hubs and agents and run the
command again.

The same command upgrades and repairs an install. Stop hubs and agents first:
the script never stops them, and a robomate process that is still running can
make the install fail. On Windows, just before replacing the install, the script
checks for programs running from the robomate tool environment or its
`robomate` launcher (other programs in uv's tool bin directory, uv included,
don't count). If it finds any, it leaves the existing install unchanged, exits
1 with step 5 not started, and lists each one with a `taskkill -F -PID <pid>`
command to stop it. When the program that started it, such as an agent or a
background service, is still running, the list names it (by PID alone when its
path can't be read). That agent or service may need restarting or reloading
afterwards (for OpenCode, `opencode reload`). If the install command itself runs
inside robomate, for example in a shell that robomate started, the script
offers no kill command for that process, since stopping it would stop the
install too: run the command again from a shell that robomate did not start. On
POSIX, and for anything the check can't see, a failure names the step, shows
uv's or git's own error, and says whether the existing install was left alone.

`uv tool upgrade robomate` is not the upgrade path: it does not apply the
locked pins and does not verify the result.

With uv's tool bin directory on `PATH` (`uv tool update-shell`), run
`robomate --help` and `robomate mcp --help` from outside the tooling checkout.
The tool includes the CLI, its runtime packages, the role guides and the skills
and can run after you remove any temporary checkout.

### Windows installer preview

Download `robomate-setup-<version>.exe` from the intended version's **Assets**
on [GitHub Releases](https://github.com/RoboNater/robomate/releases). The
`v0.2.0` release predates wizard publishing. A version ending in `-rc.N` is
a release candidate. The **Build Installer** workflow also produces a
seven-day test artifact for a selected commit, branch, or tag. The wizard
displays the resolved commit and uses the supported installer and optional
source checkout at that commit.

The wizard is unsigned. Windows SmartScreen may display **Windows protected
your PC** when you open the download. Check that the file came from the
intended robomate release before choosing **More info** and **Run anyway**,
if your Windows policy allows it.

Install MSYS2 and Git for Windows first and make Git and
any harness CLIs available on Windows PATH. Install `curl` and `unzip` in
MSYS2 if you need the wizard to bootstrap standalone uv. The wizard can also
install Python 3.12 through uv and configure the harnesses it finds. Stop
running hubs and agents before replacing an existing installation.

Use the absolute path to a new or empty directory for the optional checkout.
The corporate certificate option lets uv trust certificates in the Windows
certificate store during setup. This is for HTTPS connections through a
corporate proxy. Git and the uv bootstrap have their own trust configuration.
If your proxy requires Windows certificate trust:

- Install standalone uv beforehand. The bootstrap uses MSYS2 curl's own trust
  configuration.
- Check that `git config --get http.sslBackend` prints `schannel`. If it
  doesn't, run `git config --global http.sslBackend schannel`, or point Git's
  `http.sslCAInfo` at your CA bundle. Otherwise setup stops at the Git fetch
  with `unable to get local issuer certificate`.
- If programs need `HTTPS_PROXY` to reach the proxy, set it as a user
  environment variable before opening the wizard.

Setup logs to
`%LOCALAPPDATA%\robomate\setup.log` and
offers to open it after a successful run. Open a new terminal before trying
`robomate --help`.

## Prepare a source checkout

This step is optional and only makes the first launch from a robomate checkout
faster. After cloning or updating the checkout, sync its environment with
compiled bytecode:

```sh
uv sync --locked --all-packages --compile-bytecode --project /path/to/robomate
```

## Configure the MCP bridge

Run the installer for each harness from the environment that launches it.

```sh
robomate install codex
robomate install claude-code
robomate install --list
robomate install --check-all
```

The default user scope works across worktrees. To share the entry in a
repository, run `robomate install <harness> --scope project` from its Git
worktree. Codex loads its project configuration after the workspace is
trusted. Claude Code uses a named project approval and honors existing denies.
`--with-rules` adds a scoped instruction to use the MCP join tool when asked.
For the Cline IDE, open Configure MCP Servers and set
`CLINE_MCP_SETTINGS_PATH` to the absolute path of the file the IDE opens.
Cline 4.x uses `~/.cline/data/settings/cline_mcp_settings.json` by default.
It ignores the entry's `autoApprove` list, so turn on MCP in Cline's own
auto-approve settings. If several VS Code profiles have Cline, keep them on one
version, or the installer refuses.
Run the installer on that extension host.

An entry written before the uv tool install can still launch robomate through a
checkout:

```
uv run --locked --project <checkout> robomate mcp --harness <harness>
```

`robomate install <harness>` replaces that legacy pin with the portable
`robomate mcp --harness <harness>` entry when the harness PATH resolves to the
robomate running the command. It backs the file up first and reports what it
replaced. Existing settings keep their values: per-tool approvals (including
modes other than `approve`), Codex tool tables (including retired ones) and
explicit timeouts are preserved. The install fills in a missing required
launch, timeout or budget field and replaces a timeout value that is not a
positive number. If PATH resolves to a different
installation, the refusal names the expected bridge PATH: run the installer
from the intended installation or fix the harness PATH, then retry.
`--project <robomate-checkout>` instead asserts a specific source; omit it when
migrating a checkout pin to the tool install.

`robomate install --list` prints one verdict line per harness: `OK`, `STALE`,
`MISSING` or `NOT DETECTED`, followed by a short cause and one fix, with
`~`-shortened paths and the bridge source shown once at the top. The fix uses
the scope that decides the entry, so a project entry prints `robomate install
<harness> --scope project`; a read-only entry prints the file to edit or remove.
When a preserved operator policy is the cause (per-tool approvals, a disabled
server or configured tool limits), the fix names the setting and file to review
instead, because an install leaves that policy unchanged.
`--verbose` adds the effective scope, timeout, approval and skill detail under
each harness, including the detected version and tier. The listing exits
nonzero when a selected harness is stale, missing or not detected.

`robomate install --check-all` checks every detected harness's entry, bridge
source, tool catalog and input schemas, timeouts and skills in one pass. Exit
codes are 0 when every detected harness is current, 1 when at least one is
stale, missing or mismatched, and 2 when it cannot probe the bridge or read a
configuration file. Undetected harnesses are reported but do not fail the
check. `--quiet` prints nothing when the check succeeds.
`--require <harness>[,<harness>...]` makes a named harness that is missing or
not detected a failure. The check does not run the harness's own connection
test (`claude mcp get robomate`, `opencode mcp list`); use that separately when
you need to confirm the client itself can reach the bridge.

The installed argv is `robomate mcp --harness <harness>`. Make the intended
`robomate` executable available on the harness PATH. A uv tool install normally
puts it in the tool bin directory. When running from a source checkout, sync it
and add its `.venv/bin` on Linux or WSL, or `.venv\Scripts` on native Windows,
to the harness PATH before running the installer. Direct Python launches
keep the caller's PATH, including a directory from an activated venv. The
installer and joined launcher remove the temporary PATH entry added by a
single `uv run`. With nested uv or an inherited recursion marker, they
exclude all copies of the current uv environment's executable directory
when they cannot tell which copies came from the caller. In that case,
run from a fresh shell or put a launcher in a separate PATH directory.
A local PATH launcher can forward to
`uv run --locked --project <robomate-checkout> robomate` with the original
arguments and working directory. Run `robomate install <harness> --project
<robomate-checkout>` to assert which source the entry will use. This option
selects the expected robomate source. The current Git worktree still selects
the target of `--scope project`.

The installer checks the source of the running stdio bridge, preserves other
servers, and backs up changed files. Inspect `robomate install <harness> --list
--verbose` from the intended launch directory to see its effective scope,
bridge source, timeouts, approvals, and skills. A selected audit exits nonzero
if the entry is missing, stale, or unverified. Run `robomate install
--check-catalog` to check the bridge catalog and input schemas independently of
client configuration. That check exits 0 for current, 1 for stale, and 2 when
it cannot probe the bridge. Resolve any reported shadows at their source.
After reinstalling, start a fresh client session or reload the harness daemon
to pick up the current config and tool list. Keep hub URLs, credentials and
agent identities in the launch environment.

The installer links the `worker` and `alice-orchestrator` skills to the
checkout or installed tool that serves the bridge. On native Windows it uses
directory junctions. If linking fails, it reports the cause and copies the
source files. Reinstall backs up stale and retired skills in the robomate state
directory and reports their backup paths. A skill root such as
`~/.claude/skills` or `~/.agents/skills` can be shared by several harnesses.
When every configured harness that discovers the root resolves to the same
source as the bridge being installed, the installer retargets a stale link and
names the harnesses it also serves. A sharing harness that still pins the same
legacy checkout the selected entry is leaving counts as agreeing: the link
follows the migration to the robomate on PATH. The installer refuses only when
a sharing harness resolves to a different source, naming each source and the
harness to reinstall.

Project skills are local to each worktree. The installer adds their paths to
Git's local excludes. Commit the portable MCP entry and optional join rule when
you want to share the setup, then run the installer from each worktree. Use
user scope to share the skills across worktrees on the same machine.

### Uninstall from a harness

Run `robomate uninstall` **before** `uv tool uninstall robomate` so the command
is still on `PATH` and can match copied skills against the installed package:

```sh
robomate uninstall codex
robomate uninstall --all
robomate uninstall codex --scope project
robomate uninstall --all --dry-run
```

`robomate uninstall` removes only the `robomate` MCP entry, robomate's own
approvals (such as Codex `[mcp_servers.robomate.tools.*]` tables and Claude
Code project-server approvals), robomate skills (including retired ones) in the
selected scope, the `--with-rules` join rule if present, and (for project
scope) the Git local excludes added by the installer. Other MCP servers,
unrelated skills, and unrecognized entries are reported as left alone. Every
modified or removed file and skill is backed up under the robomate state
directory, and the backup paths are printed. Pass `--dry-run` to preview
changes without writing anything.

Exit codes: `0` when everything was removed or there was nothing to remove, `1`
when something was found but left alone, and `2` when a config file could not
be read or written (other readable items for that harness are still processed
and reported as `removed with errors`). Skills in roots shared with another
still-configured harness (such as `~/.claude/skills` or `~/.agents/skills`) are
kept for that harness until you uninstall it or pass `--all`. Repeating
`robomate uninstall` reports nothing to remove and exits `0`.

**Deleted checkout or already-uninstalled tool:** `robomate uninstall` does not
require the harness binary or the original robomate checkout to still exist.
Dangling skill links that pointed into a deleted robomate checkout or removed
`uv tool` installation are removed cleanly. If you already ran
`uv tool uninstall robomate`, run `robomate uninstall --all` from a robomate
checkout (`uv run --locked --project /path/to/robomate robomate uninstall --all`)
or reinstall the tool temporarily to clean up remaining entries and dangling
links.

## Start the hub and join the agents

From the target repository, start its hub in a terminal you can leave open.

```sh
uv run --locked --project /path/to/robomate robomate up --agents alice,bob,charlie
```

The commands below use `robomate` as shorthand for `uv run --locked --project /path/to/robomate robomate`, or for an installed executable. Keep running them from the target checkout unless you select a hub explicitly.

`robomate up` prints the hub identity, join lines and the requested worktree paths. You can also provision a worktree from another terminal with `robomate workspace <name>` while the hub is running. Start each harness in its own printed worktree and send its join line.

- Alice in Alice's worktree receives “Join robomate as alice, orchestrator.”
- Bob in Bob's worktree receives “Join robomate as bob, implementer.”
- Charlie in Charlie's worktree receives “Join robomate as charlie, reviewer.”

The bridge discovers the hub from the workspace binding, then each join returns the agent's role and workspace. Alice reads the orchestrator guide and checks the queue. The other agents wait for assignments. With the same forge login across agents, Charlie posts an agent-identified review comment and the hub records the typed reviewer verdict.

A hub belongs to its owning checkout. Another linked worktree of the target repository can run another hub with separate state, scope and agents. Use `robomate ls` to find hubs and `robomate status --hub <name-or-checkout>` to select one. A new hub stores state and token in separate directories beside the checkout. Use `robomate status --json` for their resolved paths. The operator can relocate a hub that still stores state inside its checkout with `robomate relocate`.

### Interactive joins

An interactive agent joins like a launched one: the bridge finds the hub, and
the agent calls `join(name, role)` with no `hub=` argument. You can either
**join a live session without restarting** using an operator-issued join grant,
or choose the hub before starting the harness.

**Live session without restarting (`robomate grant`).** Keep the plain shared
`robomate` MCP entry (no `--allow-hub-selection`) installed in user config
(`robomate install <harness>`), so every live session starts with an unjoined
bridge already loaded. Adding a new MCP server mid-session depends on the
harness and generally requires restarting or resuming the session (Claude Code,
Codex, OpenCode, Antigravity, Cline, and Devin all load configured stdio MCP
entries at session start), so keeping the plain entry installed avoids restarts.

When a live session's exploration or prototype is ready to enter a robomate run,
mint a single-use, short-lived grant from any terminal (requires the operator
credential):

```sh
robomate grant --name bob --role implementer
# Hub: my-hub
# Grant: K7M3P9 (id a1b2c3d4, expires ..., single-use)
# Join phrase:
#   join robomate with grant K7M3P9 as bob, implementer
```

Then type or paste the printed join phrase into your live harness session. The
agent calls `join(name="bob", role="implementer", join_grant="K7M3P9")`. The
bridge redeems the grant directly with the hub for an in-memory session
credential and binds only to that hub — it never reads the hub's bearer token
file.

- **Automatic single-hub selection and numbered selection:** When run outside a
  bound checkout and exactly one live hub is running, `robomate grant` selects
  that hub automatically without needing `--hub` or a hub ID. When multiple
  live hubs are running, `robomate grant` lists them one per line (referring to
  `robomate ls` for full details) and lets you pick by number:
  `robomate grant -n 2 --name bob --role implementer`.
- **Longer UUID-style token (`--secure`):** Pass `--secure` (or use the alias
  `robomate join-grant --secure --name bob --role implementer`) to mint a
  self-locating UUID-style grant (`rbm-join:<hub_id>:<uuid>`).
- **Continuing existing live-session work:**
  - Pass `--adopt-workspace` (supported for `implementer` and `worker` grants)
    to authorize adopting the live session's current checkout in place
    (`workspace_kind: "adopted"`) after verifying it belongs to the same
    repository, does not overlap hub state/token directories, and does not
    collide with another live agent. The implementer creates the run's
    `robomate/<hub>/<agent>/<label>` branch from its current HEAD so uncommitted
    prototype edits carry straight into the PR.
  - Pass `--start-from <branch|sha>` to carry committed prototype work into the
    first implementer assignment (works with either a clean hub worktree or an
    adopted checkout).
- **Managing grants:** `--ttl <duration>` sets lifetime (`10s`–`1h`, default
  `10m`); `robomate grant --list` (or `--list --all`) lists grants;
  `robomate grant --revoke <grant_id|code>` revokes an unredeemed grant;
  `robomate status` also lists active grants. Pass `--takeover` when
  authorizing a grant to supersede an already-live seat with the same name.
- **Single-use consumption and restarts:** The bridge redeems a grant for an
  in-memory session credential before workspace adoption or takeover validation
  runs, so a join refused during those checks still consumes the grant — mint a
  new `robomate grant` after resolving the refusal. Because the session
  credential lives only in the bridge's memory, a bridge or harness restart
  also requires minting a fresh `robomate grant` to rejoin.

**Local interactive join (before starting the harness).** Select the hub on the
CLI and let the worktree binding name it to the bridge.

```sh
robomate workspace bob [--hub <name|hub_id|checkout>]
cd <printed worktree path>
claude   # or codex / opencode / agy, using the normal shared entry
# then: join(name="bob", role="implementer"), with no hub= argument
```

`robomate workspace` creates or reuses Bob's worktree under the selected hub
and prints its path; without `--hub` it uses this checkout's hub, as the other
commands do. The worktree's binding selects the hub, so the join needs no
selector. A bridge started in a directory that is not bound to a hub refuses
`join` (and `join(hub=...)` without a grant) with “this robomate bridge has no
hub … report blocked” instead of attaching to another hub.

**Another host, or an IDE that starts MCP servers outside the opened folder.**
Set `ROBOMATE_HUB_URL` and `ROBOMATE_TOKEN_FILE` in that session's launch
environment, as in [Remote workers](#remote-workers). The pin selects the hub
wherever the bridge starts, so no flag or `hub=` argument is needed. (A remote
bridge with `ROBOMATE_HUB_URL` set can also redeem a join grant against that
configured URL without needing `ROBOMATE_TOKEN_FILE` on the remote host.)

**`robomate mcp --allow-hub-selection`** lets an unbound worker bridge accept
an agent's `join(hub=...)`. Never add it to the shared `robomate` entry or any
other user-level entry: every session of that harness loads the entry, so the
grant would let an agent choose a hub once a launcher pin is missing or
dropped, and it applies to unattended agents too (#526). The routes above make
it unnecessary for an interactive join. If it is ever needed, scope it to one
launch instead: for Claude Code, keep the shared entry clean and start with a
separate config file, `claude --mcp-config <file> --strict-mcp-config`.

Don't tell an agent to pass `hub=`. Use `robomate grant` for a live session, or
`robomate workspace --hub` / the environment pin before launch.

## Submit work

State decisions a run depends on in the issue or work file. Submit an issue
from the target checkout or give robomate a statement file. Include the intended outcome, acceptance checks and any applicable shared-counter reservation target.

```sh
robomate submit --issue 42
robomate submit statement.md
```

Use either form for a run. Each run delivers one PR or MR. The command prints the run ID and statement SHA-256. Once a live workflow exists, one additional run can queue behind it. Alice starts a submitted run from the stored statement. Use `robomate status` to see the queue, current step, PR/MR and merge gate. If Alice needs a decision, use `robomate inbox` and `robomate answer <id> "<answer>"`.

Set workflow policy in the user, repository or hub configuration layer, or pass `--policy key=value` to `submit`. For example, `robomate submit --issue 42 --policy merge_method=squash` selects squash delivery. The forge preflight checks the relevant repository settings and CI requirement. [Configuration and policy](mvp-spec.md#4-local-layout-discovery-multiple-hubs)

## Scripted run start

Before starting, run `robomate install <harness>` for each team harness.
The joined launcher checks the user-level entry for presence and checks
the client timeout and bridge budget for headless long-hold profiles. Denise
runs with MCP servers disabled.


`scripts/start-run.py` (#268) starts the hub of a fresh checkout, the three agents' worktrees, the submitted work and Alice, Bob and
Charlie headless under the launcher's supervision. The run then proceeds to a
merged PR without further input. The command runs `robomate up`, `robomate workspace`,
`robomate submit` and `scripts/agent-launcher.py start` in order. Each launcher
supervises one workflow: a queued run needs fresh launchers once it is active,
and `status` prints that reminder with the queue. Stop an attached standby
launcher first, so the next run's conversation and supervision belong together.
The same
Python runs in Bash and PowerShell; only the line continuation differs:

```sh
uv run --locked --project /path/to/robomate python /path/to/robomate/scripts/start-run.py \
  --generate-default-config ./run-config.toml
# Edit repository, run_dir and account.
uv run --locked --project /path/to/robomate python /path/to/robomate/scripts/start-run.py \
  --config ./run-config.toml --issue 42
uv run --locked --project /path/to/robomate python /path/to/robomate/scripts/start-run.py \
  --config ./run-config.toml --work-file ./statement.md --run-dir 02-work
# Save the merged settings, policy included, for the next run:
uv run --locked --project /path/to/robomate python /path/to/robomate/scripts/start-run.py \
  --config ./run-config.toml --issue 43 --run-dir 03-issue-43 --generate-config ./next-run.toml
```

```powershell
uv run --locked --project C:/robomate python C:/robomate/scripts/start-run.py `
  --config .\run-config.toml --issue 42
```

The run config is TOML. Keys match CLI options with underscores, the command line
overrides the file, and `--issue` and `--work-file` exclude each other (a CLI
selection replaces the file's). Unknown keys and wrong types are errors, and
generation refuses to overwrite a file. A relative `run_dir` is resolved under `run_parent_dir`. Use an absolute path to select a different parent.

```toml
repository = "git@github.com:your-org/your-repo.git"
run_parent_dir = "~/working"
run_dir = "01-issue-42"
# Optional short root for lane tmp directories, e.g. when the run path is long.
# lane_tmp_root = "/tmp/robomate-lanes"
account = "your-user"
reservations = "409"
bob_harness = "claude"
bob_model = "claude-opus-5-5"
bob_effort = "high"
charlie_harness = "codex"
pytest_workers = 4
# The default: uv sync in a worktree with uv.lock at its root; "none" disables it.
workspace_setup = "auto"
# Optional offline review after shutdown. Use "auto" to enable it, or
# "interactive" to run it and then open the reviewer follow-up in this terminal.
post_run_mode = "off"
# Charlie is the default; use "fresh" if Charlie uses Codex.
post_run_agent = "charlie"
# Seconds post-run waits for the team launchers to exit before refusing (0: no wait).
post_run_launcher_wait_s = 120

[policy]
merge_method = "squash"
max_review_rounds = 3
allow_no_ci = "auto"
```

For `issue = N`, `start-run.py` reads the issue from the forge before it
starts anything. It prints the issue number and title, refuses a closed issue
and an open issue that a merged change request already closes, and warns when
the run directory or hub name carries a different `i<N>` (a reused config is
easy to spot). Pass `--allow-closed-issue` to proceed anyway. A forge it cannot
read (offline, or `gh`/`glab` missing or unauthenticated) only warns.

A start clones `repository` into `<run_dir>/<hub_name>`. `hub_name` defaults
to the run directory's name and appears in branch names
(`robomate/<hub>/<agent>/<label>`). The hub keeps its state, token and the
agents' worktrees beside the clone, in `<hub_name>.robomate/<hub_name>/`. An
existing clone is reused only if its origin is `repository`; a live hub of
that clone is reused and left running, and a hub with a live or queued run is
refused. Each headless agent's launcher captures output in
`<run_dir>/logs/<agent>.log` (view or follow it with
`python3 scripts/view-agent-log.py --run-dir <run_dir> <agent> --follow`). With
`auto_start = false`, `start-run.py` writes one editable script per agent under
`<run_dir>/launch/` (`alice`, `bob`, `charlie`) and prints one short line per
script. Running a script starts the same interactive launcher from the checkout
with start-run's environment (dropping `ROBOMATE_HUB_URL` and `ROBOMATE_TOKEN*`);
the command is a list with one argument per line, so a line can be replaced,
removed or commented out, and extra arguments to the script are appended to the
command. The script returns the launcher's exit code. On Windows the default
`launch_scripts = "powershell"` writes `<name>.ps1` plus a `<name>.cmd` wrapper
(run the `.cmd` from cmd or PowerShell; it invokes
`powershell -NoProfile -ExecutionPolicy Bypass -File` so the default execution
policy allows it); `launch_scripts = "bash"` (`--launch-scripts bash`) writes
`.sh` scripts for MSYS2/Git Bash, converting the Windows `PATH` to POSIX form
(`cygpath -up` with a POSIX fallback) before launching the command. POSIX hosts
always write `.sh`.
`launch/README.txt` has one line per generated script. A later start-run
regenerates the scripts, keeping an edited file as `<file>.bak` and saying so.
Interactive commands also append launcher diagnostics to the agent log while
harness output stays on the terminal. Both modes use
`sessions/<agent>.jsonl` and `sessions/<agent>-bridge.jsonl` for
[session and bridge evidence](development/agent-recovery.md#starting-under-the-launcher).
The hub launcher's log is `logs/hub.log`. A headless `agent-launcher.py resume <agent>`
appends its whole-line output to the same agent log, using the log directory
the run's Denise settings record, while still printing it; a tiny
`<agent>.log.lock` beside it coordinates whole-line appends with
`start-run.py`'s launcher. It warns and continues if the log cannot be opened
or written. `start-run.py` prints `--log-file` in its resume hint only when the
run recorded no log directory.
Once all agents have joined, the command prints
Denise's consultation command so you can start a doctor session while the run is
still live. The command stays in the foreground until the
run is done, or its agents are released, even after every launcher it started
has exited; only then does it report the run's status, where its closeout
reports are, a runnable `agent-launcher.py ask` command for each agent and
Denise's doctor command again, and stop the hub if it started it. A launcher you
resumed by hand therefore keeps its hub until the run ends. That stop also comes
under `on_done: standby`, which keeps worker rows joined at `done`: a worker you
started by hand (`auto_start = false`) or resumed by hand after start-run's own
launchers exit is stranded when start-run stops the hub. start-run warns when a
worker is still `idle` or `busy` at that stop; start each agent fresh with the
next run. Keeping the hub past `done` is post-MVP
([#842](https://github.com/RoboNater/robomate/issues/842)). Restart a stopped hub with
`robomate up` in the clone; its state is kept. If the restarted hub is serving
the run when start-run checks after its original hub exits, start-run waits
for that run and leaves the restarted hub running. If the restart is not yet
serving the run at that check, start-run reports the exit and ends its wait.
After a launcher fails, the command prints the `agent-launcher.py resume <agent>`
line to run while the hub is up; it does not exit on that failure while the run is unfinished, so
resume the agent, or press Ctrl-C, which stops the agents and the hub this
command started. A reused hub that stops answering ends the wait after a few
unanswered status reads.

For an [automatic post-run review](development/agent-recovery.md#post-run-review),
set `post_run_mode = "auto"`; for the review and its follow-up in the same
terminal, set `"interactive"`. The default is `"off"`. These top-level TOML
settings also appear in
`--generate-default-config` and `--generate-config`. The CLI overrides them with
hyphenated names such as `--post-run-agent fresh`. The settings belong to
`start-run.py`; individual launch and resume commands do not trigger a review.

| Setting | Value |
| --- | --- |
| `post_run_mode` | `off` (default), `auto` (review after shutdown), or `interactive` (review, then `ask post-run` in the same terminal). |
| `post_run_agent` | `charlie` (default), `alice`, `bob`, or `fresh`. Saved reviews support Claude Code and Codex by default. |
| `post_run_harness`, `post_run_model`, `post_run_effort` | Optional fresh-reviewer overrides. Harness choices are `claude` (or `claude-code`), `codex`, and `opencode` with opt-in. |
| `post_run_allow_unsandboxed` | Defaults to `false`. Set to `true` to allow OpenCode or native Windows Claude Code without an OS shell sandbox. |
| `post_run_prompt_file` | Optional UTF-8 template path, relative to the config file in TOML or the current directory on the command line. |
| `post_run_lessons_issue`, `post_run_nits_issue`, `post_run_live_validation_issue` | Optional issue references. Empty values omit those checks. |
| `post_run_timeout_s` | Review limit in seconds. The default `0` uses the launcher's one-hour limit. |
| `post_run_launcher_wait_s` | Maximum seconds post-run waits for the team launchers' locks to clear before refusing (default `120`). `0` refuses immediately. |

Auto mode runs the review after the launchers exit and the hub started by
`start-run.py` stops. `start-run.py` passes `post_run_launcher_wait_s` to
post-run and includes it in the generated
`<run_dir>/launch/post-run` script (`.ps1` + `.cmd` on Windows, `.sh` on POSIX
or `launch_scripts = "bash"`); the short retry line prints that script's path.
The script reproduces start-run's own post-run call: the same argv (including
the configured `--launcher-wait-s`), `cwd = <checkout>`, and start-run's
environment without `ROBOMATE_HUB_URL` or `ROBOMATE_TOKEN*`. When the wait is
non-zero, the log says how long post-run will wait. With `auto_start = false`,
`start-run.py` did not start the launchers, so post-run waits up to that limit
for their locks to clear and prints which agents still hold them. Every
post-run failure or skip writes the retry script and prints its path. Interactive
mode runs the same review and then opens `ask post-run` in the same terminal;
Ctrl-C at that prompt leaves the saved report and writes/prints the
`<run_dir>/launch/follow-up` script that reproduces the follow-up call. Ctrl-C
during the run skips the review. A failed or refused review leaves the run's
exit code intact and prints the post-run script path; interactive mode does not
open the follow-up. The full command stays in the script and in
`logs/start-run.log` for reference; `launch/README.txt` lists one line per
script.

`start-run.py` also skips the automatic review — in both `auto` and
`interactive` mode — when it reused a hub it did not start, because it does
not stop hubs it did not start and a review needs a terminal workflow whose
team launchers have exited. The same skip (with its own message) applies to a
restarted operator-owned hub, an escalated workflow, and another workflow
pending at shutdown. To retry by hand after a reused hub: wait until that hub
has shut down (`robomate down` in its owning checkout, or it stops itself)
and the selected workflow is `done` or `abandoned` with the team launchers
exited, then run the retry command `start-run.py` printed — it carries the
same `post_run_*` settings and `--launcher-wait-s` — or the canonical manual
command given in [the review's own section](development/agent-recovery.md#post-run-review).
The hub may be stopped for this; a manual run refuses at once while a team
launcher still holds its lock unless you pass `--launcher-wait-s SECONDS`
(#1024).

### Asking an agent after the run

The final report prints an `agent-launcher.py ask` command for each agent. It opens that
agent's saved conversation interactively and needs no hub, so it also works
after the hub is stopped:

```sh
uv run --locked --project /path/to/robomate python /path/to/robomate/scripts/agent-launcher.py \
  ask bob --hub /path/to/run/scripted --fork
```

To follow up with the agent that wrote a post-run review, use its recorded
conversation instead of guessing an ID:

```sh
uv run --locked --project /path/to/robomate python /path/to/robomate/scripts/agent-launcher.py \
  ask post-run --hub /path/to/hub-checkout --run RUN_ID
```

`ask post-run` reads `<state>/runs/<run_id>/post-run/record.json`, opens the
review's conversation with its hub tools off, and keeps the review's sandbox
and token-directory deny. A review recorded with `--allow-unsandboxed` is
followed up with the same opt-in. This follow-up has the review's forge access,
so you can ask it to file the issues it proposed. If the record is missing or
has no conversation ID, the command refuses and names the next step (rerun
`post-run`, or `ask <agent> <ID>`); see
[Following up with a review](development/agent-recovery.md#following-up-with-a-review).

#### Post-run review sessions: where they live and cleaning up

Since PR #930 (#913), a post-run review's harness session is persisted on disk —
a fresh Claude Code review takes the launcher's exact session ID without
`--no-session-persistence`, a saved Claude Code review resumes with
`--fork-session`, Codex `exec` runs without `--ephemeral`, and an OpenCode
review is a normal persisted session — which is what lets `ask post-run`
reopen it. `post-run/record.json` records the conversation ID and its
`conversation_source` (`saved`, `launcher` or `harness`; `null` with a
`conversation_note` when the harness printed no ID, so there is nothing to
reopen until a rerun records one).

The session lives in the harness's own store, **not** with the review's
report: `<state>/runs/<run_id>/post-run/` holds only `report.md`, `prompt.md`
and `record.json` (each rerun in a `rerun-*` subdirectory), and
`<state>/sessions/<agent>.jsonl` is robomate's launcher evidence for the team
agents, not the reviewer's transcript. By harness:

| Harness | Where the persisted session lives |
| --- | --- |
| Claude Code | `$CLAUDE_CONFIG_DIR/projects/*/<conversation_id>.jsonl` (default `~/.claude/projects/...`) |
| Codex | a rollout under `$CODEX_HOME/sessions` (default `~/.codex/sessions`); find the thread with `codex resume` in the workdir |
| OpenCode | the store `opencode session list` reads in the workdir (by default under `$XDG_DATA_HOME/opencode`, default `~/.local/share/opencode`) |

No robomate command deletes these sessions: `robomate clean` (see
[Clean up](#clean-up)) removes the hub's agent worktrees, local agent branches
and recorded temp areas and keeps durable hub state and run reports, and it
does not reach a harness profile. To clean up after a review: finish any
follow-up first, then delete that one conversation from the harness's own
store — the transcript or rollout for the ID in `record.json`, identified
through the harness's session list, never a whole profile — and, when the
report itself is no longer wanted, the run's `post-run/` directory (deleting
`record.json` makes `ask post-run` refuse with its no-record next step). Check
`conversation_source` before deleting: a `saved` review resumed a team agent's
own conversation (Claude Code forks it), so that transcript may still be the
one `ask <agent>` or resume needs. Until cleaned up, these transcripts
persist in your user profile and grow with each review; there is no automatic
purge.

Hub tools are switched off for the conversation, so ask Bob to read the
closeout reports from `<state>/runs/<run_id>/closeout/` (the report prints the
full path; the state is `<run_dir>/<hub_name>.robomate/<hub_name>/state`).
`--fork` keeps the original transcript: Claude Code uses `--fork-session`,
Codex `codex fork`, OpenCode 1.x `--fork` (OpenCode 2.x's interactive CLI does
not support `--fork`, so `ask --fork` refuses it on 2.x). OpenCode 1.x is
**deprecated**: kept in the code but not tested, not fixed, and not covered by
acceptance runs; use 2.x ([#518](https://github.com/RoboNater/robomate/issues/518),
[OpenCode version support](#opencode-version-support)). Claude Code and Codex
get the launcher's sandbox grants and run the Linux sandbox preflight.
See [Asking an agent](development/agent-recovery.md#asking-an-agent) for token
read controls and the per-invocation override.

### Consulting Denise about a run

`start-run.py` persists Denise's effective settings (and the run's log directory)
in `<state>/runs/<run_id>/denise/settings.json` and prints the consultation
command once all agents have joined, and again in the final report. Paste that
command into another terminal — with saved settings and no other runs on the hub,
it needs only `--hub <checkout>` (plus `--run <run_id>` while other runs exist).
From the hub checkout or inside `<state>/runs/<run_id>/`, you can also call
`doctor` with no flags at all, or override any option explicitly:

```sh
uv run --locked python scripts/agent-launcher.py doctor \
  [--hub /path/to/hub-checkout] [--run RUN_ID] [--harness opencode]
```

Selection order: from inside `<state>/runs/<run_id>/` (including
`denise/workspace`), `doctor` resolves both the hub and the run from that path
and refuses conflicting `--hub` or `--run` flags; otherwise `--hub` defaults to
the current git checkout and `--run` defaults to the hub's only run or its only
unfinished run (printing the choice and reason, and listing runs when ambiguous).
`--harness`, `--model`, `--effort` and `--clean-login` take explicit flags first,
then the run's saved `denise/settings.json`, or refuse naming `--harness`.
Overriding `--harness` to a different harness drops the saved model and effort.

Denise opens a fresh interactive consultation on the hub host. The selected
hub's local state must contain `runs/<run_id>/manifest.json`. A stopped hub
still supports offline diagnosis. For a missing or mismatched manifest,
check the run ID and owning checkout or restore the matching saved manifest.
Pass `--target` with the Git checkout root if the affected project is in a
separate checkout.

<a id="opencode-version-support"></a>

**OpenCode version support.** OpenCode 2.x is the supported and tested OpenCode
version; 1.x remains in the code, best effort, until removed separately
([#518](https://github.com/RoboNater/robomate/issues/518)). OpenCode 1.x is
**deprecated**: kept in the code but not tested, not fixed, and not covered by
acceptance runs. Use OpenCode 2.x. The doctor harness table below and the other
user-facing docs link back to this single statement.

| Doctor harness | Login and access |
| --- | --- |
| Claude Code and Codex | Use the operator's login by default. Choose `--clean-login` for a separate per-run profile. The launcher passes selected directories, disables MCP and requests interactive permissions. Actual Claude Code shell containment on Windows depends on the installation. |
| OpenCode 1.x (**deprecated**: kept in the code but not tested, not fixed, and not covered by acceptance runs; use OpenCode 2.x — see [OpenCode version support](#opencode-version-support), [#518](https://github.com/RoboNater/robomate/issues/518)) | Uses a separate per-run profile. Use `/connect` if the provider needs login. The launcher checks `opencode debug config` for enabled MCP, approves the selected external directories at the tool layer and asks for other external access. Shell commands retain OS access. Use on a trusted host. |
| AntiGravity (`agy`) | Uses a separate per-run home and checks `agy login --status` before launch. Keyring-backed sign-ins remain available with `--clean-login`. The launcher configures an empty MCP profile, review prompts and scoped workspace directories. On Linux (`agy` 1.5.18), treat it as trusted-only across **all** tools, not only the terminal sandbox: an outside-root `read_file` and a `run_command` `touch` both succeeded (`exit 0`). `agy` also rewrote `settings.json`, dropping `toolPermission` and `allowNonWorkspaceAccess` while keeping `agentMode: ""`, `colorScheme`, `enableTerminalSandbox: true`, `permissions.deny: ["mcp(*)"]` and `trustedWorkspaces`; whether the CLI or our key names cause the rewrite is not established ([#783](https://github.com/RoboNater/robomate/issues/783)). On native Windows, the sandbox blocked the outside write (`Access denied`, `exit 1`). |
| OpenCode 2.x | An isolated doctor consultation completed on native Windows (`2.4.2`) after manual model selection and startup-file approval. The earlier `2.4.1` doctor checks on Linux and native Windows were a partial pass because OpenCode repeatedly prompted on granted run roots ([#740](https://github.com/RoboNater/robomate/issues/740)). Doctor uses a separate per-run profile with `--standalone` so the shared background service cannot leak global config or MCP servers. The launcher prompts before importing the selected provider login into private temporary storage and removes the copy on exit. Use `--clean-login` with `/connect` for a separate login, or `--no-warning-on-shared-credentials` to share without a prompt. The launcher verifies `opencode debug config --standalone` has no enabled `mcp.servers` entries, sets ordered tool permissions asking by default with tool read and write access on the selected roots and read-only access to the Denise guide and the run's indexed log directory, and passes `model` via `OPENCODE_CONFIG_CONTENT`. Before launch it lists `opencode models --standalone` and refuses when the requested model is not usable in that profile or the list cannot be verified, naming the profile's sign-in step, instead of letting OpenCode fall back to another model. The interactive grant is fixture-tested; its live check is tracked in [#783](https://github.com/RoboNater/robomate/issues/783). Shell commands prompt and retain OS access. Use on a trusted host. |
| Devin and a doctor terminal on a worker-only host | Deferred. Run the doctor on the hub host with a supported harness. |

With OpenCode 2.x, doctor passes the effort as a model variant when a model is
specified. The variant has not yet been confirmed in an interactive session;
that check is tracked in [#783](https://github.com/RoboNater/robomate/issues/783).
Other versions, or a missing model, use the default effort and print a note.
With no model the profile's default applies; when the requested model is not
usable in the profile or the model list cannot be verified, doctor refuses
before launching and prints the profile's sign-in step. If the effective MCP
check fails, check the OpenCode
version and the generated or managed config, or select another doctor harness.
The required Windows CI job covers the commands with fake harnesses in
PowerShell and Git Bash. The [M7 acceptance record](evidence/m7-20261127.md)
documents live OpenCode and AntiGravity access and interactive startup.
OpenCode doctor permissions and effort are tracked in
[#740](https://github.com/RoboNater/robomate/issues/740) and
[#741](https://github.com/RoboNater/robomate/issues/741).

For a remote worker, add `--remote-worker bob=worker-host` to the doctor command
on the hub host. The index attributes remote workspace evidence to that host
and marks its launcher sessions unavailable. Run guarded resume on the worker
host with its original hub URL, local token file and session directory. See
[remote joined agents](development/agent-recovery.md#remote-hosts).

The doctor prints the context and a fresh Markdown report path under
`<state>/runs/<run_id>/denise/`. Starting the consultation requests diagnosis.
Ask explicitly before restarting a hub or agent, replacing an attached
predecessor or handing work back. Use the operator's own terminal for recovery
commands that need a hub token or machine operator credential when the doctor
profile cannot access it. Keep credentials out of reports. See the
[local Denise guide](denise/guide.md) for permissions, decisions and evidence.

### Stopping and resuming one agent mid-run

The command prints each agent's launcher PID when it starts it. To take one
agent out of the run without stopping the others, send SIGTERM to that
launcher (`kill <pid>`): the launcher stops the harness it started and exits,
the other agents keep working, and the hub stays up. The command keeps it up
until the run is done or the agents are released, even after every launcher it
started has exited.

To talk to the stopped agent in the context of the run, open its saved
conversation with the launcher's interactive resume:

```sh
uv run --locked --project /path/to/robomate python /path/to/robomate/scripts/agent-launcher.py \
  resume bob --hub /path/to/run/scripted --interactive
```

It prints the fixed continuation to send once the conversation is open; the
hub tools stay available, so the agent can read the run. Use `ask bob` instead
when you only want questions and no hub work. When it should rejoin the run,
hand it back headless:

```sh
uv run --locked --project /path/to/robomate python /path/to/robomate/scripts/agent-launcher.py \
  resume bob --hub /path/to/run/scripted
```

Recovery verifies the saved conversation, the same hub and the stopped
predecessor before it launches; its checks and controls are in
[agent recovery](development/agent-recovery.md#resuming-by-hand), not
repeated here.

Every agent's harness, and so its `robomate mcp` bridge, gets the agent's
declared identity: `HUB_HARNESS`, `HUB_HARNESS_VERSION` (from the CLI's own
`--version`, probed before anything starts), `HUB_PROVIDER` (from the model, as
`run_common.resolve_provider` reads it), `HUB_MODEL` and `HUB_EFFORT` (#402). A
pinned model is recorded with source `env`. Codex forwards no variable to an
MCP server unless told, so its launch names them in `-c mcp_servers.robomate.env.*`.
Each agent also gets an owner-only `UV_CACHE_DIR=<run_dir>/tmp/<agent>/uv-cache`
(#285), granted to its sandbox together with `gh`'s cache directory (#883), as
is its lane tmp directory, plus the run's `PYTEST_XDIST_AUTO_NUM_WORKERS`.
The launcher sets them in the harness's environment directly, with the
host's own path spelling, so no shell needs an export line. Its launch rows
record them, and `agent-launcher.py resume` applies them again. By default the
cache's parent, `<run_dir>/tmp/<agent>`, is the agent's lane tmp directory
exported as `TMPDIR`, `TEMP` and `TMP`. Set the opt-in `lane_tmp_root` run key
to move only that directory to `<root>/<run_id>/<agent>`, so a long run or lane
name doesn't have to fit the socket limit; `UV_CACHE_DIR` stays in `run_dir`.
`start-run.py` creates each per-agent directory with an exclusive create and
mode `0700` on POSIX, refuses a root that is itself a symlink (name the real
directory instead), a root or directory another user owns, or a pre-existing
run directory, records each path in the launcher's launch rows, and prints
`<root>/<run_id>` at the end. Choose a root this user owns, preferably under
your home directory rather than a shared `/tmp`. `robomate clean` removes the recorded
per-agent directories and the empty run directory once the run has finished;
you can also remove them yourself. On Linux, Claude Code's bridge sockets
(`claude-http-<16 hex>.sock` and `claude-socks-<16 hex>.sock`) allow the lane
tmp directory at most 72 bytes: `start-run.py` reports an over-long one and
refuses it before any agent starts, and `agent-launcher.py start` and `resume`
refuse it too. Pick a shorter `lane_tmp_root`, `run_parent_dir` or `run_dir`,
or repair a saved value with `agent-launcher.py resume <agent>
--lane-tmp-dir <shorter directory>`.

Key run options

| Key | Purpose |
|---|---|
| `repository`, `run_parent_dir`, `run_dir` | The clone is `<run_dir>/<hub_name>`; new optional `hub_name` and `hub_port` (0: first free from 8420). |
| `lane_tmp_root` | Optional short root for lane tmp directories: `<root>/<run_id>/<agent>`. Empty keeps `<run_dir>/tmp/<agent>`. Only the lane tmp directory moves; `UV_CACHE_DIR` stays in `run_dir`. `start-run.py` creates the directories exclusively and owner-only, refuses a symlinked root, another user's root or a pre-existing run directory, records each path and prints the run's path at the end. `robomate clean` removes the recorded directories and the empty run directory after the run finishes; you can also remove them yourself. |
| `issue` / `work_file` | Mutually exclusive. The statement goes to `robomate submit`, with the counter text below. |
| `account` | Required. The statement ends with `Forge comment identity account: <account>.`, which Alice uses for comment identities. |
| `reservations` | Adds the reservations issue and counter procedure to the statement; without the key it says no issue was supplied. |
| `forge` | Passed to `robomate up --forge`. Empty (the new default) detects the forge from the origin. |
| `allow_closed_issue` | Default `false`. An issue run reads the issue from the forge before anything starts, prints its number and title, and refuses a closed issue or an open one a merged change request already closes. Warnings also name a run directory or hub name with a different `i<N>`. Set `true` (`--allow-closed-issue`) to start anyway; an unreadable forge only warns. |
| `alice_*`, `bob_*`, `charlie_*` harness, model, effort | Passed to `agent-launcher.py start`. The run TOML's `<agent>_model` and `<agent>_effort` hold only the starting model and effort; mid-run switches use `agent-launcher.py resume <agent> --model <id> [--effort <level>]` (after stopping any running supervisor), which updates both harness flags and `HUB_MODEL`/`HUB_EFFORT`/`HUB_PROVIDER` and records the new values in the session log for later plain resumes. Names and roles stay fixed: Alice orchestrator, Bob implementer, Charlie reviewer. |
| `denise_settings_from`, `denise_*` | Defaults to Bob's settings. Choose Alice, Bob, Charlie or `none`; `none` requires an explicit `denise_harness`. Model and effort inherit only when the harness matches. Empty overrides select the harness defaults when changing harnesses. Effective settings and the log directory are saved to `runs/<run_id>/denise/settings.json`; the doctor command is printed once the team joins and again in the final report. `denise_clean_login = true` (`--denise-clean-login`) requests a separate login for Claude Code, Codex, or OpenCode 2.x. `denise_no_warning_on_shared_credentials = true` (`--denise-no-warning-on-shared-credentials`) skips the OpenCode 2.x sharing prompt. AntiGravity can reuse the OS keyring. See [Consulting Denise](#consulting-denise-about-a-run). |
| `auto_start` | `false` writes editable interactive launch scripts under `<run_dir>/launch/` and prints one short line per agent, then keeps the hub up until the run is done, its agents are released, or Ctrl-C. |
| `launch_scripts` | Windows script flavour for generated launch and retry scripts: `powershell` (default; `.ps1` plus a `.cmd` wrapper) or `bash` (`.sh` for MSYS2/Git Bash; `--launch-scripts bash`). POSIX hosts always write `.sh`. |
| `allow_unsandboxed` | Linux only, default `[]` (repeatable CLI `--allow-unsandboxed AGENT`). Names the agent(s) (`alice`, `bob`, `charlie`) allowed to continue if sandbox preflight fails; other agents keep the refusal. Still runs the verifier, prints a loud warning at startup and in the final report, records the override in the session log, and includes `--allow-unsandboxed` in printed resume hints only for the named agent(s). See [Ubuntu 24.04 host setup](#ubuntu-2404-host-setup). |
| `pytest_workers` | Sets the agents' `PYTEST_XDIST_AUTO_NUM_WORKERS`; 0 clears an inherited value. |
| `workspace_setup` | Shell command run in each agent worktree before launch, with its isolated cache and temporary directory. `"auto"` (the default, also used when the key is absent or empty) runs `uv sync --locked --all-packages --dev --compile-bytecode` when the worktree has a `uv.lock` at its root and does nothing otherwise, so targets that are not uv projects start untouched. `"none"` (compared case-insensitively, ignoring surrounding whitespace) disables setup; any other string is run as given. On manual resume it runs again if `.venv` is missing, keeping the setting the start recorded (an explicit `"none"` stays off). A failure stops that agent’s launcher and prints the output; during `start-run` startup, a launcher failure aborts the team and stops the hub, as with other preflight failures. Setup time counts against `join_window_s` (120 seconds by default); a cold sync on a slow link is best given a larger window. Setup output appears on failure. |
| `stall_after_min`, `stall_action_after_min` | Read as `[policy]` keys. |
| `--generate-default-config`, `--generate-config` | A merged config also saves `[policy]`. |

Policy, including `merge_method`, `max_review_rounds`, `allow_no_ci`,
`reviewer_harness_differs` and `stall_after_min`, is set per run
in `[policy]` or with `--policy k=v` (repeatable, TOML values). It goes to
`robomate submit --policy` over the hub, repository and user configuration
layers. Its keys, tables and value types are checked against the hub's own
policy model before anything starts. Rules that compare two fields, such as
`stall_action_after_min` above `stall_after_min`, are left to `submit`, because
a layer may set the other field. The launcher's resume bounds are top-level
keys: `max_resumes` (-1, the default, is unlimited), `resume_delay_s`,
`resume_max_delay_s`, `resume_total_s`, `resume_series_reset_s`, and the
fast-exit warning and cap `warn_fast_exits` (default 2) and `max_fast_exits`
(default 0, opt-in). The #169
warning and cap keep their defaults (3 and 6 consecutive long failing runs); to
change them, add `--warn-series-resets` or `--max-series-resets` on the launcher command line (0 disables either).
The fast-exit warning (#1043/#1160) fires after `warn_fast_exits` consecutive
runs that exit non-zero in under `--fast-exit-max-s`, 30 s by default, with no
hub-visible progress. The default has no cap: the launcher keeps retrying with
its backoff and `resume_total_s` budget, so a model session limit that resets
within the budget recovers automatically. After the warning threshold it
raises one operator notice on the hub, visible in `robomate status` and
`robomate inbox` with the agent, exit code, last harness error, attempts and
next retry time; the workflow stays active, and recovery clears the notice.
Setting `max_fast_exits` (or `--max-fast-exits`) above 0 opts into the cap:
after that many consecutive fast exits with no hub-visible progress the
launcher exits 9 and resumes nothing until an operator resumes it by hand.
0 disables the warning or cap.

The hub collects agent retrospectives before release and exports them to
`<state>/runs/<run_id>/closeout/`. The command prints that path. Put per-run
instructions in the statement of work. Each assignment gives the worker the
stored statement's SHA-256 so it can read the statement verbatim.

For an agent-driven check without real harnesses, `dev/fakes/mock-harness.py
--install DIR` writes `claude` and `codex` shims: scripted stand-ins that join
through `robomate mcp` and play their roles to a `done` run. Put `DIR` first on
`PATH`, inside the isolated smoke recipe. A local-path repository has forge
`unknown`, which has no orchestrator guide appendix (#481), so set
`forge = "github"` for such a check.

## Remote workers

Start the hub with a listener and a public URL the worker can reach over a
trusted network. Replace the example URL with your hub host's address.

```sh
robomate up --bind 0.0.0.0 --public-url http://192.0.2.10:8420
```

On the worker host, place the hub bearer token in a private file, outside the
clone. Run the following there with its native Git and robomate installation,
then start the harness in the clone and send Bob's join line.

```sh
robomate workspace bob --clone /path/to/agents/bob \
  --hub-url http://192.0.2.10:8420 --token-file /private/path/hub-token
```

Robomate verifies the hub and gets the origin for the clone from it. The
clone's local binding lets the configured MCP bridge find the hub and read
the token. If you set `ROBOMATE_HUB_URL` and `ROBOMATE_TOKEN_FILE` for a
remote launcher, use the verified endpoint and that same private file. For
Windows workers with a hub in WSL, check the public listener from PowerShell
with `curl.exe -fsS http://<WSL-IP>:8420/healthz`. If WSL changes its address
after restart, update the hub's public URL and the worker's endpoint.

The scripted path also accepts `--remote-worker bob` and prints the worker-host
setup and start commands. See the launcher recovery guide for a remote worker's
guarded resume. [Remote host recovery](development/agent-recovery.md#remote-hosts)

## Linux sandbox grants

For robomate runs, `workspace_setup` defaults to `"auto"`, so the launcher syncs each worktree whose root has a `uv.lock` (with `uv sync --locked --all-packages --dev --compile-bytecode`) and its uv cache before the sandbox starts; first validation then needs no PyPI network grants. Set `workspace_setup = "none"` to disable it, or give another shell command to replace it.

### Ubuntu 24.04 host setup

For both Codex and Claude Code, the known-good setup from [#498](https://github.com/RoboNater/robomate/issues/498) uses `/usr/bin/bwrap` with [Claude Code's AppArmor profile](https://code.claude.com/docs/en/sandboxing) and keeps `kernel.apparmor_restrict_unprivileged_userns=1`. Inspect `scripts/host-setup/ubuntu-24.04/install-bwrap-apparmor.sh --dry-run`, then an operator can run the installer with sudo. It backs up Ubuntu's old profile, installs and loads the replacement, prints undo instructions, and verifies as the invoking user. Do not replace a profile installed by another application without resolving that conflict first. Run `scripts/host-setup/ubuntu-24.04/verify-sandboxes.sh` without sudo to check the host; `--with-claude` also makes a model call to check Claude Code. After a reboot check `sudo aa-status | grep bwrap` (reboot persistence has not yet been verified).

| Profile on bwrap | Userns restriction | Codex | Claude Code | Nested userns |
| --- | --- | --- | --- | --- |
| Ubuntu bwrap-userns-restrict | 1 | passes | fails | fails |
| none | 1 | fails | silently unsandboxed | fails |
| none | 0 | passes | passes | passes |
| Ubuntu bwrap-userns-restrict | 0 | passes | fails | fails |
| Claude Code bwrap | 1 | passes; HOME write refused | passes; HOME write refused | passes |

The earlier #438 `bwrap-userns-restrict` recommendation breaks Claude Code even with the sysctl disabled. The replacement lets any local code use the general bwrap launcher to obtain a capable user namespace. This is narrower than setting the sysctl to 0 for every program, but weaker than Ubuntu's restrictive bwrap profile. Ubuntu 25.04 and later ship the restrictive profile in the `apparmor` package; the same conflict may apply there, unverified. Avoid profiles attached to user-writable copies of bwrap.

The joined-agent launcher runs model-free checks on every Linux host before start and resume, including hosts outside Ubuntu, and refuses to launch if they fail. It requires `/usr/bin/bwrap` and nested user namespaces; a launcher already inside a sandbox may fail the probe. An operator who cannot fix the host yet can override a failing check per agent with `--allow-unsandboxed` on `agent-launcher.py start` or `resume` (or `allow_unsandboxed = ["charlie"]` / `--allow-unsandboxed charlie` on `start-run.py`). There is no global environment variable or default override, and other agents keep the refusal. Under the override the launcher still runs the verifier, prints the failure and a loud warning naming the agent(s), and records `sandbox_check: "overridden"` and `sandbox_check_failure` in `sessions/<agent>.jsonl` (also surfaced by `robomate status` and repeated by `start-run.py` at startup and in its final report). An overridden agent **will not run with proper sandboxing** (commands may run outside the harness sandbox, behind only the harness permission gate, or not at all) and **may not work at all** if the harness cannot run commands without its sandbox; Claude Code still receives `failIfUnavailable: true` by default under the override, which may stop it at startup. A later `resume` does not inherit the override and re-checks the sandbox unless `--allow-unsandboxed` is passed again. Prefer fixing the host with `scripts/host-setup/ubuntu-24.04/install-bwrap-apparmor.sh`. The nested userns probe detects the restrictive profile that Claude's startup check alone misses. Operators launching agents by hand should run the verifier themselves before launch.


These grants were measured for **Claude Code 2.1.337** and **Codex 0.174.0**
with **uv 0.13.7** and **gh 2.106.0** on Linux on 2026-12-07 (#395, #883); the
token `denyRead` evidence below is from the earlier #316 measurement. Harness
sandboxes change often; M3's `robomate certify`
(§9.3) re-measures them, including branch creation, commit and push. Save the grants for each repository and agent in the harness configuration.

For a generated worktree, run `git rev-parse --git-common-dir` there to find
`<common>`; resolve a relative result against that working directory. A
linked worktree's `.git` is a file, not the common directory. With a hub on
the main checkout, `<common>` is that main checkout's `.git` directory.
The git-root entries in the examples below are for generated linked worktrees,
and the cache entries follow them. Remote full clones need grants for their
own Git layout.

**Claude Code 2.1.337 (Linux).** Add these settings (substitute the actual
hub token directory) to the harness settings used for the session:

```json
{
  "sandbox": {
    "enabled": true,
    "allowUnsandboxedCommands": false,
    "failIfUnavailable": true,
    "network": {
      "allowedDomains": ["github.com", "api.github.com"]
    },
    "filesystem": {
      "denyRead": ["<root>/<hub>/token"],
      "allowWrite": ["<uv-cache>", "<gh-cache>"]
    }
  }
}
```

`allowUnsandboxedCommands: false` forbids `dangerouslyDisableSandbox`, so a
sandboxed agent cannot reach the host's SSH keys by bypassing the sandbox
(#936); fetch forge state over HTTPS inside the sandbox instead.

No filesystem write grant is needed for a linked worktree: Claude Code makes
the common directory writable and protects `config` and `hooks/` itself.
Both hosts are needed: in this run Alice's first `gh` command with only
`github.com` allowed was denied with `deny network-outbound api.github.com:443`
and `Post https://api.github.com/graphql: not in this command's allowed_domains`;
the same command succeeded after allowing `api.github.com`.

Two cache grants are needed. `<uv-cache>` is the run's per-agent cache or,
without one, the real path printed by `uv cache dir` (normally `~/.cache/uv` on
Linux): without it, `uv run --no-project --with six==1.16.0` exits 2 with
`Could not acquire lock … Read-only file system`. `<gh-cache>` is the directory
`gh` resolves (`$XDG_CACHE_HOME/gh`, else `~/.cache/gh`): without it,
`gh run view <id> --log-failed` exits 1 with `creating cache entry: … read-only
file system` when the log is not cached yet. With the log already cached the
command succeeds without the grant, so a test needs an uncached run. The
launcher adds both grants. If a cache directory is missing on a fresh host, the
launcher creates it before starting the sandbox; a path it cannot create, or
that is not a directory, is omitted instead of granted, so Codex's `bwrap`
never receives a missing writable root and the first `gh` or `uv` cache write
still works inside Claude Code's sandbox (#953).

Under auto mode this network list is a default, not a boundary: an agent can
widen `sandbox.network.allowedDomains` for a single command without prompting
the operator. This was seen with `api.github.com`, `pypi.org` and
`files.pythonhosted.org`. Operators who need a hard boundary should use a mode
where widening prompts them. Revisit this if widening is seen for hosts other
than package indexes and the forge.

A sandboxed Claude Code session can leave unreadable placeholder files under
`.claude/`, such as `.claude/loop.md`, and a repository-wide
`ruff format --check .` then fails reading them. Repository owners can exclude
`.claude` in their formatter config, as this repository did in
[PR #569](https://github.com/RoboNater/robomate/pull/569); otherwise the worker
guides tell sandboxed agents to scope a whole-tree check to tracked files and
say so in the result.

The token `denyRead` was measured by the operator on 2.1.312: an empty tmpfs
hides the directory inside the Bash sandbox, so opening the token fails with
`No such file or directory`. The MCP bridge runs outside that sandbox and
still reads it; this run's Claude Code agents joined with the deny configured.
Operator-typed `!` shell commands run outside the sandbox and cannot measure
these restrictions. Agents never open the token themselves.

**Codex 0.174.0 (Linux).** Set `workspace-write` in the session's `config.toml`.

```toml
sandbox_mode = "workspace-write"

[sandbox_workspace_write]
network_access = true
writable_roots = [
  "<common>/worktrees/<agent>",
  "<common>/objects",
  "<common>/refs",
  "<common>/logs",
  "<uv-cache>",
  "<gh-cache>",
]
```

`<uv-cache>` is the absolute path printed by `uv cache dir` (normally
`~/.cache/uv` on Linux); it is needed for this repository's `uv run` checks,
where without it the operator measured `Could not acquire lock` /
`Read-only file system (os error 30)`. `<gh-cache>` is the directory `gh`
resolves (`$XDG_CACHE_HOME/gh`, else `~/.cache/gh`); without it,
`gh run view <id> --log-failed` fails with `creating cache entry: … read-only
file system` on a run whose log is not cached yet. The launcher creates a
missing cache directory before launch and omits one it cannot create, or that
is not a directory (#953). The worktree itself and the
harness's temporary directory are already writable.
Never grant `<common>` itself: that opens shared `config` and `hooks/` while
Codex still protects the worktree's own gitdir inside it. Grant the four
specific git paths above instead. The launcher's `workspace-write` settings
provide no path-specific read-deny. Newer Codex releases support separate
named permission profiles with filesystem denies. Those profiles are outside
the measured `workspace-write` grants used by this launcher.

On both harnesses, create branches with
`git switch --no-track -c <branch> origin/<default>` and push with
`git push origin <branch>` without `-u`, because upstream tracking writes
protected git config. Agents never delete branches, local or remote; Codex
cannot take `packed-refs.lock` under the narrow grant. Branch cleanup is an
operator action (Step 8's `robomate clean`).

### Co-located or private GitLab hosts

Claude Code's Linux sandbox proxy refuses any outbound host that resolves to
loopback, a link-local address or one of the machine's own interfaces, even
when the host is in `sandbox.network.allowedDomains`. A GitLab host co-located
on the same machine, or a corporate host reached through such an address,
therefore fails a forge check with
`deny network-outbound gitlab-box.local:443`; `robomate certify` Cycle 3 then
reports `gitlab_auth` as failed.

Keep the certification probe and its `shell-deny` canary inside the sandbox and
exclude only the robomate-owned utility, by its narrow command prefix:

```json
{
  "sandbox": {
    "excludedCommands": ["robomate forge*"]
  }
}
```

```sh
robomate forge auth-check --forge gitlab --host gitlab-box.local \
  --output certification-gitlab-auth.json
```

A top-level `robomate forge ...` command runs with host network access,
discards the raw API response, and prints and writes compact JSON such as
`{"forge":"gitlab","host":"gitlab-box.local","ok":true}`. It exits 0 when
authenticated, 1 when it is not, and 2 for invalid input. A chained command
(`robomate forge ... && cat <canary>`) returns to the sandbox, and every other
sandboxed command keeps `denyRead` on the token directory. Do not exclude raw
`gh` or `glab`: their flags (`--body-file`, arbitrary endpoints) could reach
paths the sandbox denies, while `robomate forge` validates the forge hostname
and keeps `--output` inside the working directory.

`"robomate forge*"` is the match measured on Claude Code `2.1.337`;
`"robomate forge"`, `"robomate forge:*"`, `"robomate forge *"` and
`"robomate"` did not match the standalone command, and `"robomate:*"` matched
but is broader. The measured behaviour is a plain string-prefix match, so
`"robomate forge*"` also matches a top-level `robomate` subcommand whose name
starts with `forge`. The only such subcommand is the operator-only
`robomate forget` (#1034). The launcher and certification keep the measured
pattern unchanged, and `robomate forget` refuses to run while a launched
agent's environment is present (`AGENT_NAME`, `ROBOMATE_HUB_ID`,
`ROBOMATE_HUB_URL`, `ROBOMATE_LAUNCH_HUB_CHECKOUT`, `ROBOMATE_TOKEN` or
`ROBOMATE_TOKEN_FILE`); the refusal happens before it reads or writes the
registry. Its audit: it can read the machine `hubs.json` and registered
`hub.json` files (never token contents) and modify the machine registry, a
stopped hub's `hub.json`, and its `up.lock`; it refuses live hubs and deletes
no state, reports or tokens. A CLI hygiene test builds the top-level
subcommand set from the CLI parser producers (`cli.main` and
`forge.add_subparser`) and fails on any new `forge`-prefixed top-level
subcommand beyond this reviewed, guarded overlap. Whether Claude Code `2.1.337`
actually runs `robomate forget` outside the Linux sandbox is the live probe
tracked on [#1035](https://github.com/RoboNater/robomate/issues/1035); this
guard does not depend on that result, and a narrower pattern such as
`"robomate forge auth-check*"` has no measured evidence on `2.1.337` yet.

The joined-agent launcher adds `"robomate forge*"` to its
generated Claude Code settings when the checkout's origin host is not
`github.com`; a `github.com` origin keeps the ordinary network grant and gets
no exclusion. The utility is a stepping stone toward hub-brokered forge
credentials ([#404](https://github.com/RoboNater/robomate/issues/404)).

### Hub token controls by harness

Joined agents use the configured robomate MCP tools for all hub access. The
bridge reads the token on their behalf. The guides forbid agents from reading
the state or token directory, regardless of the harness controls below.

The [harness and grant record](harnesses.md#hub-token-read-controls)
lists the launcher controls and identifies guide-only token read boundaries.
The [certification procedure](harnesses.md#run-a-certification-attempt) measures
the effective configuration on a disposable hub.

## Answering escalations

When Alice needs a decision only you can make, she calls `ask_user`. The hub
keeps the question and sets the workflow to `escalated`, and `robomate status`
shows the count as `Operator questions: N  (see robomate inbox)`. Run these
from the run's `hub-target` checkout, or from anywhere with
`--hub <name | hub_id | checkout path>`:

```sh
uv run --project /absolute/path/to/robomate robomate inbox
uv run --project /absolute/path/to/robomate robomate answer 3 "yes, file it"
uv run --project /absolute/path/to/robomate robomate answer 4 --option 2
```

`inbox` lists each open question with its id, when it was asked, the asking
actor, the question, and any numbered options (`--json` prints the same list as
JSON). `answer` takes either the answer text, quoted, or `--option N` to send
option N's text, and prints `Answered question <id>: <answer>`. The commands are
the same in PowerShell; quote the answer with `"..."` or `'...'`.

`robomate status` and `robomate inbox` also show active launcher operator
notices for the live run, such as a fast-exit loop warning, with the agent, exit
code, last harness error, attempts and next retry time. A notice never pauses
or escalates the workflow, and it clears when the agent recovers (a resumed run
outliving the fast-exit threshold or making hub-visible progress) or when its
launcher stops. `robomate status --json` carries `operator_notices`; `inbox
--json` keeps its open-question list shape.

A question takes one answer: a second `answer` to it is refused, because Alice
may already have acted on the first. Answering sends `hub.answer` with the operator token `robomate
up` created beside the machine's hub registry, which agents never hold. The hub
records the answer, its time, and actor `operator`, and Alice receives it as a
`user_answered` event. Workers can read the answer with
`get_operator_answer(question_id)`. Agent text in the inbox is shown with
control characters escaped.

Asking or answering in Alice's chat is not an escalation path: only an answer
given with `robomate answer` counts as an operator decision.

## Status, shutdown, and report

When the workflow is finished, Alice releases the workers. In the hub's owning
checkout, stop the hub you started with:

```sh
uv run --project /absolute/path/to/robomate robomate down
```

### The run headline

`robomate status` opens with a headline block between rules, then the hub and
agent detail described below:

```text
── RUN 20261123_14b361f1 ─────────────────────────────────────────────
State:     ACTIVE
Questions: 0 open operator questions
Step:      REVIEW r1 (charlie)   approved: no
PR:        #649 @ e04bed6   for #377   started 2026-11-23 05:21:12 (42 m ago)
Delivery:  pending
Findings:  0 unresolved
Closeout:  steps not recorded
Retrospectives: collection not requested
Gate:      14:02:11 (4 m ago)  CI pending (test, windows)  head matches: yes  base behind: no  mergeable: clean (CLEAN)
Agents:    3 alive · 0 stalled · 0 lost    Queue: 0
──────────────────────────────────────────────────────────────────────
```

- `State` is upper-case on its own line, so a `watch` or `grep` catches
  `ESCALATED` (or any other state needing you) at a glance.
- `Questions` is the open operator-question count with
  `(see robomate inbox)` when it is not zero. `--inbox` prints the same content
  as `robomate inbox` directly below the headline; without the flag, question
  text never appears in `status`.
- `Step` names the current open task's role and assignee (with its review round
  `r1`, `r2`, … where the task is a review) and whether a typed reviewer
  approval is bound to the head under review. The `PR` line carries the PR or
  MR number and short head. With no open task, `Step` names the last terminal
  step instead.
- `PR` names the run's PR or MR number and short head, the issue it addresses
  (or the statement's source and short SHA-256 when the statement names no
  issue), and the start time with its age. The date appears when the run did not
  start today and ages roll over to hours and days. Before a submitted result
  binds a PR, the line names the hub's run branch instead —
  `none recorded (branch robomate/<hub>/<agent>/<label>)` — and still shows the
  issue and start.
- `Delivery` shows the hub's recorded delivery state. `Findings` counts
  unresolved typed finding IDs. `Closeout` counts incomplete steps when the
  checklist or its results are recorded. `Retrospectives` shows the number of
  agent reports submitted out of the number expected once collection is requested.
- `Gate` is the latest stored merge-gate reading for the run: time and age, the
  CI summary with pending or failed check names, `head matches`,
  `base behind` and `mergeable` with the forge's merge-state status. With no
  reading it says `no gate reading yet`. **`--live`** makes read-only forge
  queries, prints the gate reading labelled `live`, and writes nothing; a forge
  failure prints `live failed: …` and falls back to the stored reading without
  failing `status`. With no recorded PR, `--live` first looks up the open PR/MR
  for the run branch in your own repository (`gh pr list --head` on GitHub, the
  equivalent `glab` query on GitLab): exactly one match is used and labelled
  `found by branch` on the `PR` line, then its gate is read like a recorded
  PR's. On that reading, `head matches` compares the PR against the head the
  lookup itself returned, not a recorded or approved head. Zero or several
  matches show none and name the reason. A PR found this
  way is never written back; binding still comes only from a submitted result.
  With a recorded PR, `--live` uses it and makes no branch query. Both use only
  your existing `gh`/`glab` login.
- `Agents` counts alive, stalled, lost, released and not-heard agents and the
  queue length. Right after a hub restart, an agent whose last heartbeat or
  call predates this hub process is shown as `not heard from since restart`
  and is not counted alive until it contacts the hub again; the stored
  `alive` lifecycle and the lost and sweep rules are unchanged.
  **`--activity`** adds one line per agent, the orchestrator included: the last
  hub call or action, its UTC time and age, and the task it concerns or
  `holding`.

`--brief` prints only the headline block (including `--activity` lines when
asked), for `watch -n 2 robomate status --brief`. `status` makes no forge call
unless `--live`, so it stays cheap.

Below the headline, every agent line also shows its current task role, last
call, last progress as `HH:MM:SS (N m ago)`, and the path of its harness
session log where the hub's session directory has one. The latest progress
note is escaped and truncated to one inert line; `--notes` prints the full
escaped note. Notes are untrusted agent text, are never interpreted, and never
appear under `--brief`.

When the hub reports a join's negotiated wait profile, `status` adds a
`WARNING` under a launched agent whose hold is the 100 s fallback or
negotiated below the profile for the mode its bridge reported, naming the
effective hold, the profile maximum and the `HUB_MCP_TIMEOUT_S`, client-timeout
and `HUB_MAX_WAIT_S` settings to check. A known mode is compared directly and a
launched agent at its full profile stays silent. A profile reported without a
launch mode names it `unknown` instead of omitting the field. That covers both
a manual bridge and a rejoin after a hub restart that re-advertises only the
budget. A fallback without a declared launch mode cannot be judged, so `status`
prints an informational `wait profile: launch mode unknown, …` line instead of
a `WARNING`; a known negotiated mode is still compared directly. The bridge's
`join` telemetry event records the same four fields and whether the warning
condition held, so a post-run review can find a degraded join; a bridge that
only reconnects after a hub restart writes no join event.

`--json` carries the same facts additively: a `run` object (status, created,
age, branch, PR/MR URL, head and approved SHAs, issue or statement source and
SHA, review rounds used, current and last task, `delivery_state`,
`unresolved_findings`, `incomplete_closeout_steps`, `retrospective_submitted_count`
and `retrospective_expected_count`), a `gate` object (or `null`), and
per agent `last_call_at`, `last_progress_at`, `last_progress_age_s`,
`current_task_role`, `latest_note`, `latest_note_escaped`, `session_log`,
`wait_profile` and
`heard_since_start` (whether this hub process has heard from the agent;
`alive` remains the stored lifecycle). The orchestrator object also carries
`wait_profile` when this hub process negotiated one.
The top-level `idle_after_s` is the hub's not-listening threshold.
`--live` adds `live_gate` and `live_gate_error`; a `live_gate` reading carries
its `pr_url` and `pr_found_by_branch` so tools can tell a branch lookup from a
recorded binding.
Existing keys and their meaning are unchanged. A hub older than these fields
still prints, with `not reported by this hub` where they are missing.

`robomate status` marks an agent `STALLED` when its bridge still heartbeats but it has made no hub call, task progress or event consumption for `stall_after_min`, and names the evidence; it is a warning, not a lifecycle change (see [agent recovery](development/agent-recovery.md#an-agent-that-stops-working-but-keeps-running)). Before that threshold, a live agent with no task, no hold and no hub call for the hub's `idle_after_s` (120 s) prints `not listening` with its last hub call: nudge that live session with `Continue.`, or, if its CLI already exited, resume the exact saved conversation with `agent-launcher.py resume <agent>` (takeover only for a conversation that joined). A healthy hold, an open task, a released agent, a lost bridge, a paused or escalated workflow and a done or queued run print their own state instead. `robomate status --snapshot [--stopped-at UTC_TIME]` prints the before-snapshot guarded manual resume asks for, from read-only calls that never take over Alice's session.

`robomate status` also shows closeout collection for the current or most recent
run: not requested, collecting with a deadline, or finalized; submitted/expected
counts; submitted authors and timing labels; and missing authors and reasons.
It shows no retrospective text and changes no collection state. In `status --json`,
these are the additive `closeout.state`, `deadline`, `submitted_count`,
`expected_count`, `submitted`, `missing` and `export_error` fields. The per-run
`export_error` covers only the displayed run. The top-level
`closeout_export_errors` list contains `{run_id, error}` for every outstanding
export failure, so failures stay visible when a queued or newly started run
becomes current. Each successful retry removes its run from that list.

### Reading the operator timeline

Run `robomate log` or `robomate log --timeline` to view the selected hub's
read-only, payload-free operator timeline (both forms use the same safe view).
The command requires the operator credential and accepts `--run RUN`,
`--follow`, `--tail N`, `--json`, `--notes`, `--limit N`, `--cursor CURSOR` and
`--hub HUB`.

By default, the timeline prints only closed-set labels (event kinds/states,
task roles/states, outcomes/verdicts, gate statuses, question states) and
validated identifiers, SHAs and PR/MR references. It never prints decision keys,
summaries or rationales, task titles or instructions, question/answer/withdrawal
text, worker progress notes, closeout report prose, or raw event payloads.
Records are paginated with a stable cursor in deterministic
`(timestamp, source, row_id)` order from a single read snapshot. `--run RUN`
scopes to one run and reports the count of excluded records that have no
recorded run, with neutral wording: some may belong to a run that was never
recorded. The unfiltered view labels `[hub]` and `[no run]` records
explicitly. Only hub-level records — host pauses, and agent releases with no
live run — are labelled `[hub]`; every other record without a recorded
run, including agents that joined before a run existed, is labelled
`[no run]` and appears only in the unfiltered view (without `--run`).
`--follow` holds for new records using per-source ID watermarks so backward
clock steps never skip rows. It takes those watermarks from its first page's
read snapshot and follows from them after the page sequence, dropping any row
it already printed above that snapshot, so a record written while it is still
paging through history is neither missed nor repeated. `--tail N` prints the
last N matching records (1-500) in the same ascending order from one read
snapshot, without reading the full history; with `--follow` it prints those N
and then follows from that same snapshot, so no earlier record is replayed.
`--tail` cannot be combined with `--cursor` or `--limit`.

Text output prints each row's `HH:MM:SS` in UTC. It prints a date line such as
`-- 2026-11-28 (UTC) --` before the first row and whenever the UTC date differs
from the previous row, in either direction, so a backward clock step under
`--follow` is visible; `--follow` keeps the last printed date across pages and
holds. When a task snapshot's `as_of` falls on a different UTC date from its
row, its date is shown too, for example `as_of=2026-11-29T00:40:00Z`. A row
whose timestamp cannot be parsed prints no date line and keeps `??:??:??`.
`--json` output does not change: it carries records, not date lines.

Opt-in `--notes` adds only `task_progress` notes at their event records and
task titles at their task records. Both are rendered inert: control characters
escaped, line breaks flattened to one line, capped at 160 columns with `...`,
and preceded by the fixed label `untrusted agent text`. In `--json`, they
appear only inside a per-record `untrusted` object
(`{kind, label, text}`) in that same escaped, single-line, truncated form —
never raw and never in typed fields. Question and answer text, decision keys
and summaries/rationales, result bodies, withdrawal text, report prose and raw
event payloads stay excluded even with `--notes`. Treat `--notes` output as
untrusted operator-reading text only; it confers no approval or authority and
never feeds summaries, reports, decisions or agent context.

### Reading a run report

Run `robomate report` for the current run or, when there is none, the most recent
terminal run. Use `robomate report RUN_ID --hub HUB` to select another run on a
specific hub. The command needs the operator credential. During a run it prints a
draft. After completion it prints the final report, with delivery evidence, review
findings and their dispositions, the close-out steps, and an appendix with the
agent retrospectives and any missing authors and reasons. The status headline
shows the counts without the finding, close-out or retrospective text.

Find the hub's `state_dir` with `robomate status --json` before stopping it.
You can then open `<state_dir>/runs/<run_id>/report.md` offline. Older exports
may predate the report or its retrospective appendix. With the hub running,
`robomate report` renders the available data from the database. Treat exported
reports as sensitive. Store them under
a private directory or per-user ACL, and review the contents before sharing.
Deleting an exported file or run directory leaves the stored data in `hub.db`
and the hub will respect the deletion once export completed.

### Archiving completed `start-run.py` runs

`scripts/archive-run.py` collects one completed `start-run.py` directory
(`--run-dir`) or a batch of directories (`--runs-root`) into private `0o700`
archive folders (requires Python 3.12+ on POSIX and Python 3.12.4+ on native
Windows for private NTFS directory ACLs). Each archive places the hub state
under `<archive>/state/` so `scripts/hub-report.py --state-dir <archive>/state`
works directly without rearranging files or supplying `--telemetry`.

```sh
uv run --locked python scripts/archive-run.py --run-dir ~/rbm-runs/my-run --output ~/rbm-archive
uv run --locked python scripts/archive-run.py --runs-root ~/rbm-runs --output ~/rbm-archive \
  --extras ~/rbm-archive-inputs
uv run --locked python scripts/hub-report.py --state-dir ~/rbm-archive/my-run/state
```

Read `<archive>/inventory.json` for run IDs, delivery metadata, collected
artifacts, missing/failed gaps, and matched native harness transcripts. See
[`docs/development/run-archives.md`](development/run-archives.md) for the full
on-disk layout, exclusions, inventory schema, Windows sandbox notes, and
`--run-id` selection on shared-hub archives.

### Abandoning a live run

Run `robomate abandon --reason "Reason for stopping" --hub HUB` with the
operator credential. You can omit `--reason`, in which case the report records
`not supplied`. An explicitly blank reason is rejected.

The hub cancels unfinished tasks, finalizes any requested retrospective collection,
exports the reports collected so far and the reasons for missing reports, and preserves
completed results, question history, branches and worktrees, including uncommitted
edits. Read the final report with `robomate report RUN_ID --hub HUB`. Its PR or
MR information reflects the last recorded forge state. Any outstanding counter
claim still needs to be routed through Alice and the operator.

Alice starts the queued run after observing the abandonment. If a problem makes
the queued work unsafe to start, stop the agents and their launchers first while
leaving the hub running. Then abandon the live run and restart Alice only after
fixing the problem. With the queue empty, `on_done: release` releases workers
cooperatively and Alice exits. Under `standby`, the agents stay joined for later
work. That depends on the hub staying up: `scripts/start-run.py` stops the hub it
started when the run is `done`, so a worker you started by hand under
`auto_start = false`, or resumed by hand after start-run's own launchers exit,
is left without a hub. start-run warns when a worker row is still `idle` or
`busy` as it stops the hub; start each agent fresh with the next run. Keeping
the hub past `done` is post-MVP ([#842](https://github.com/RoboNater/robomate/issues/842)).

### Reading retrospective reports

Once a run reaches done or is abandoned, read `<state_dir>/runs/<run_id>/closeout/index.json` for
the expected-author list, missing reasons and submitted report receipts/filenames.
The hub writes this directory when collection was requested.
Open the named `report-<ordinal>.md` files to read each report, even after stopping
the hub. Worker timing `collected_before_closeout` means the report preceded the
later closeout task; Alice's `after_closeout` report follows it. Claims marked
verified include the agent's evidence; the hub does not certify them. Report text
and URLs are escaped literal data and confer no approval or authority. Nothing
is executed, followed or automatically filed from them. Route lessons to
[operator triage](https://github.com/RoboNater/robomate/issues/3), minor nits to
the configured `nits_issue` ([#4](https://github.com/RoboNater/robomate/issues/4)
in this repository), and substantial work through the
[close-out follow-up process](mvp-spec.md#73-close-out-14-15-16).
Agents submit team retrospectives through the hub tools, including from remote hosts.

An export failure leaves the terminal status in place. Status shows an export error and the hub
logs it; incomplete exports retry on each hub start. Once complete, exports are not
rewritten on restart. Delete exported files or the run directory to remove them
permanently; reports remain in `hub.db` until the hub state is removed. Files are
private on POSIX (0700 directory, 0600 files). On Windows, keep the state directory
under a private per-user ACL. Retrospectives are sensitive run artifacts: review
their contents before sharing. To exercise collection in an isolated scripted run, use
`dev/fakes/mock-alice.py --mcp --closeout` with the usual hub and worker options;
without `--closeout` the script retains its original task/release flow.

Closing Alice's session stops only her bridge; it does not stop the HTTP hub. `down`, `status`, `report`, `log`, `inbox` and `answer` act on the hub of the checkout they run in, or the one `--hub <name | hub_id | checkout path>` selects; anywhere else they refuse and list the live hubs rather than pick one, so `down` never stops a hub you did not select. `robomate ls` lists every hub on the machine, live or stopped, with its name, owning checkout, repository and URL; `robomate status` shows one hub's name, checkout, repository, state directory and hub log path (`Log:`, normally `<state_dir>/logs/hub.log`, which holds no token values). If the hub is unreachable, inspect its `hub.json` PID and listener before taking action.

A stopped hub keeps its registry entry, so its name stays taken and its port stays
reserved for its next `up`. When you no longer need a stopped hub in the list, remove
the registry entry and release the port; keep the stored state (these are operator-only; agents never call them). `robomate forget` also refuses to run with a launched agent's environment present ([prefix-overlap guard](#co-located-or-private-gitlab-hosts), #1034):

```sh
uv run --project /absolute/path/to/robomate robomate forget <name | hub_id | checkout path>
uv run --project /absolute/path/to/robomate robomate forget --all   # every stopped hub
```

Forgetting deletes nothing: the hub's database and run reports are kept; hub.json keeps
its identity and last address, records the released port, and clears its pid. Only the
registry entry goes, so the hub leaves `robomate ls` and its port becomes reusable. A
legacy hub's name (state in the checkout's `.robomate/`) becomes reusable too; a hub kept
beside its worktrees keeps its name taken by its directory under the worktree root,
which still holds its state, until you remove or relocate that state. A live hub is never forgotten: stop it first. The forgotten hub's next `up`
takes the first free port from 8420 and says that its port was released and names the
new one, since remote agents configured with the old port need the new one. If another
hub has taken the freed name since, that `up` is refused; rename with
`robomate up --name <new>`. A rename starts a new worktree/branch namespace: agent
worktrees and `robomate/<old>/…` branches made under the old name keep it. To stop
every running hub at once:

```sh
uv run --project /absolute/path/to/robomate robomate down --all
```

This stops each live hub with the operator credential and reports what it stopped;
state and reports are kept. Removing hub state stays a separate, explicit operator
action.

On Linux or macOS, `ss -ltnp 'sport = :8420'` shows the listener for the default port. On Windows, `Get-NetTCPConnection -LocalPort 8420` shows its owning PID. Compare it with the PID in the hub's `hub.json` (in the `state_dir` that `robomate status --json` reports) before stopping a process manually. A merged PR closes its issue when its body contains `Closes owner/repo#N`.

Keep the run's hub state (`hub-target.robomate/` beside the checkout, or a legacy hub's `hub-target/.robomate/`) for its report, including after shutdown.
Submit another statement to reuse a hub for a sequential run, or select a second
checkout and hub for work in parallel. The diagnostic report reads the hub state
that `robomate status` shows. Alice's MCP rows have `boundary=mcp`, `actor=alice`, and nonzero `content_bytes` after calls with text results. Worker HTTP rows have `boundary=a2a`.

```sh
uv run --locked python scripts/hub-report.py --hub /absolute/path/to/my-run/hub-target
```

`--hub` takes a hub name, `hub_id` or checkout path like `robomate status --hub`, and without
it the report is of the hub the current directory's checkout is bound to or owns.
`hub-report.py` asks `robomate status --json` where that hub keeps its state, running or stopped.
For the state directory of an earlier run (a legacy hub's `hub-target/.robomate`), pass it with
`--state-dir`.


The hub records each completed merge-gate call in `gate_reading` (DB schema v13),
independently of call accounting. The report shows the PR/MR heads, CI checks,
mergeability, base freshness, elapsed time, and any gate error code. Check names
are capped at 256 characters in storage and sanitized and truncated for display;
`--no-labels` omits check names and base branch labels. For pre-v13 databases,
the report still extracts readings from Alice's decision rationales. Those old
readings cannot be recovered during migration if Alice never logged them.
Readings taken before workflow initialization retain a NULL workflow ID and are
included in the run's report once its workflow has been initialized.

---

## Clean up

After delivery, stop the hub with `robomate down` in its owning checkout.
Run `robomate clean` there (or select it with `--hub`) to remove the selected
hub's generated agent worktrees, its local `robomate/<hub>/...` branches, and
the per-agent temporary areas its finished runs recorded. Clean requires a
stopped hub. By default it removes a worktree whatever its state, including
uncommitted changes, a detached HEAD or commits no remote ref reaches, and
deletes the hub's agent branches whether or not their merge is proven. Before
it drops work no remote ref reaches, it prints the worktree path or branch name
and head SHA; the commits stay recoverable with `git branch <name> <sha>` until
git's garbage collection runs.

Pass `--safe` for the conservative cleanup: it refuses a worktree with
uncommitted changes or unpushed commits and keeps a branch unless its exact tip
is proven merged. Temp areas are still removed under `--safe`, because they
hold scratch files, never work that needs review. Run `git fetch --all --prune`
first either way, so remote-tracking refs reflect published work and deleted
remote branches.

The temporary areas come from the hub's session records: each compact
`lane_tmp_dir` and per-agent `uv_cache_dir` that a launch row recorded for a
finished run (`done` or `abandoned`), plus an empty `<lane_tmp_root>/<run_id>`
directory those runs leave behind. Only recorded paths are considered. A
recorded path is refused when it is, or passes through, a symlink or junction;
is not a directory; is, contains or lies inside the hub's state, checkout, the
current directory, a registered git worktree, or a shared user cache
(`uv cache dir`, gh's cache); or **is or contains** the effective temp root, a
`TMPDIR`/`TEMP`/`TMP` override, one of the platform's shared temp directories
(`/tmp`, `/var/tmp` on POSIX; `%SystemRoot%\Temp` and the user temp directory on
Windows), or `lane_tmp_root` itself. A directory *beneath* a temp root or
`lane_tmp_root` is the normal per-agent area and is removed; only the root
itself and an ancestor whose removal would take it are protected, so a
`lane_tmp_root` under `/tmp` works. Removal never follows a symlink inside an
area, and an ancestor replaced by a link after the launch row was written makes
the path ineligible. An area whose launcher process is still running, or whose
run has no manifest or is not `done`/`abandoned`, is skipped with a message, and
every recorded area nested inside it is kept with it. The empty lane run
directory is removed only when no recorded area beneath it was kept. Clean
prints every path it removes.

Clean never removes the current directory, a worktree holding hub state or
credentials, another hub's worktree, a worktree locked for another reason, or a
remote branch. It keeps durable hub state and run reports.
Workspaces, cleanup and hub lifecycle commands are operator actions. Clean
also does not remove a post-run review's persisted harness session, which
lives in that harness's own store rather than in hub state; see
[Post-run review sessions: where they live and cleaning up](#post-run-review-sessions-where-they-live-and-cleaning-up).
