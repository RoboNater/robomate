# Configure the robomate MCP entry and skills in each agent harness

Use [`robomate install`](user-guide.md#configure-the-mcp-bridge) for the portable
MCP entry. If you already installed it, continue at [User skills](#user-skills).
The path-pinned setup below and `scripts/check-mcp-tools.py` stay available
through M3 Step 5.

You are setting up this machine so AI coding-agent harnesses can join a robomate hub. robomate (github.com/RoboNater/robomate) is a local hub that a small team of agents joins through an MCP bridge, `robomate mcp`. Each harness needs one **static, user-level** MCP server entry named `robomate`, which runs that bridge from a fixed robomate checkout. Configure it for each of these that is installed: **Claude Code**, **OpenAI Codex CLI**, **OpenCode** and **Google Antigravity** (`agy`).

## Input

ROBOMATE_CHECKOUT = `$HOME/lw/w535-robomate/active-install`

(Operator: set this for the machine before sending. On native Windows, give an absolute path with forward slashes, e.g. `C:/Users/me/robomate`.)

Resolve the path to an absolute one yourself, since harness configs generally don't expand `$HOME` or `~`. If it doesn't exist, or isn't a robomate checkout (it should contain `pyproject.toml`, `uv.lock` and `packages/cli`), stop and ask.

## The entry

For harness `<h>` (one of `claude-code`, `codex`, `opencode`, `antigravity`), the server command is:

```
uv run --locked --project <ROBOMATE_CHECKOUT> robomate mcp --harness <h>
```

That is, the command `uv` with the remaining words as its argument list.

Rules:

- Name it exactly `robomate`, at **user (global) scope**, not project scope.
- For an interactive join, follow [Interactive joins](user-guide.md#interactive-joins) in the user guide; never add `--allow-hub-selection` to this entry.
- **No token, no hub URL, no identity and no paths other than `--project`.** Don't set `ROBOMATE_HUB_URL`, `ROBOMATE_TOKEN*`, `AGENT_NAME` or any `HUB_*` variable in the static entry except `HUB_MCP_TIMEOUT_S` where specified in the table below. The bridge finds the hub from the agent's worktree. robomate's launcher supplies identity on each launch: for Codex it adds `-c mcp_servers.robomate.env.<KEY>=…` overrides, which must merge into this entry.
- No `--role` and no `--name`. The agent declares both when it calls `join`.
- Don't limit the tool list (no `enabled_tools`-style allow-list) unless the harness requires one. The same entry serves orchestrators and workers.

Settings that unattended runs need. Harness config formats change, so confirm the current location and key names in each harness's official documentation (search the web) for the installed version. If a key has been renamed, use the current name and say so in your report.

| Harness | User-level config (typical; confirm) | Settings beyond the command | `HUB_MCP_TIMEOUT_S` in the server environment |
|---|---|---|---|
| Claude Code | `~/.claude.json`, or `.claude.json` in `CLAUDE_CONFIG_DIR` | `"type": "stdio"` and per-server `"timeout": 1900000` (milliseconds). Update the named server in the config because `claude mcp add` cannot set its timeout. | `"1900"` in `env`. |
| Codex CLI | `~/.codex/config.toml` (`%USERPROFILE%\.codex\config.toml` on Windows; `$CODEX_HOME/config.toml` if `CODEX_HOME` is set), table `[mcp_servers.robomate]` | `command`, `args`, `startup_timeout_sec = 120`, `tool_timeout_sec = 1900` (an idle call holds 1800 s plus 15 s HTTP margin). Approve every bridge tool, because unattended runs can't answer approval prompts: one `[mcp_servers.robomate.tools.<tool>]` table with `approval_mode = "approve"` for each tool name from step 4. | `"1900"` in `env`. |
| OpenCode | Global config: `~/.config/opencode/opencode.json` or `opencode.jsonc`. Native Windows 2.4.2 uses `%USERPROFILE%\.config\opencode` by default and honors `XDG_CONFIG_HOME`. **2.x:** key `mcp.servers.robomate`. **1.x (deprecated):** key `mcp.robomate`. | **2.x (recommended):** `"type": "local"`, `"command": ["uv", "run", …]` (the whole command as one array), `"disabled": false`, `"codemode": false` (exposes direct `robomate_*` tools instead of Code Mode), `"timeout": {"startup": 1900000, "catalog": 1900000, "execution": 1900000}` (milliseconds). **1.x (deprecated):** `"enabled": true`, scalar `"timeout": 1900000`. | `"1900"` in `environment`. |
| Antigravity (`agy`) | The user-level MCP config `agy` reads. robomate's launcher has used `<home>/.gemini/config/mcp_config.json`; confirm against current docs. Key `mcpServers.robomate` | `command`, `args`, `"timeoutSeconds": 1900`. If `agy` requires an `enabledTools` allow-list, list every tool from step 4. | `"1900"` in `env`. |

**OpenCode 1.x is deprecated:** kept in the code but not tested, not fixed,
and not covered by acceptance runs; use OpenCode 2.x. See
[OpenCode version support](user-guide.md#opencode-version-support) and
[#518](https://github.com/RoboNater/robomate/issues/518). The 1.x config keys
in the table above are kept only for someone already on 1.x.

`HUB_MCP_TIMEOUT_S` advertises the configured client budget to the bridge in
seconds, including for OpenCode. Set the client timeout as well. Without a
budget advertisement, the bridge uses the 100 s fallback hold. Claude Code's
static entry advertises its budget. Claude interactive sessions retain a
100 s hold. The launcher selects the 1780 s print profile using
`HUB_HARNESS_MODE="print"` only for print sessions, and labels interactive
launches `interactive`. The installed 1900 s budget leaves 105 s above the
bridge's 1795 s HTTP hold (1780 s plus the 15 s margin), and the hold stays
below the observed 1800 s silent idle abort. The per-server timeout trial used
7200000 ms and held 2000 s; the installed 1900000 ms value is unconfirmed and
tracked by the operator check in #567. A headless long-profile launch whose
entry advertises no sufficient budget now fails its MCP preflight instead of
silently holding for 100 s.

OpenCode 2.x (verified on `2.4.1` on Linux and `2.4.2` on native Windows) uses the `mcp.servers.<name>`
layout, object timeouts (`startup`, `catalog`, `execution` in milliseconds),
and `"codemode": false` to expose `robomate_*` tools directly rather than
through the Code Mode `execute` sandbox. **OpenCode 1.x is deprecated:** kept
in the code but not tested, not fixed, and not covered by acceptance runs; use
2.x (see [OpenCode version support](user-guide.md#opencode-version-support),
[#518](https://github.com/RoboNater/robomate/issues/518)). OpenCode 1.19.x converts
the V2 layout to the flat `mcp.robomate` form and drops its object timeout; use
the flat form above only on 1.x hosts. Codex documentation has moved to
learn.chatgpt.com; its keys remain unchanged, and a running app-server daemon
may need a restart to load changes. Antigravity uses the path above; its
`timeoutSeconds` covers both connection and tool calls, and `enabledTools` is
optional. `codex mcp add` cannot set timeouts or approvals, and `agy mcp add`
cannot set a timeout.

## User skills

Read `SKILL_INSTALLABLE` in [`scripts/check-mcp-tools.py`](../scripts/check-mcp-tools.py)
from ROBOMATE_CHECKOUT. Each entry set to `True` installs the corresponding
`ROBOMATE_CHECKOUT/skills/<name>/` directory. Entries set to `False` are
retired. Keep backups of those entries outside the harness discovery paths.
If you previously installed the robomate `worker` skill, remove it from the
harness skill directories below because `join` supplies the worker guide.

The setup and checker cover these user skill directories. Use the native
user home for `~` (`%USERPROFILE%` on Windows).

| Harness | Install here | Also check existing installs | Reference |
|---|---|---|---|
| Claude Code | `~/.claude/skills/`, or `$CLAUDE_CONFIG_DIR/skills/` when set | | [Claude Code skills](https://code.claude.com/docs/en/skills), [settings directory](https://code.claude.com/docs/en/settings) |
| Codex CLI | `~/.agents/skills/` | `$CODEX_HOME/skills/` (defaults to `~/.codex/skills/`) | [Codex skill discovery](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills), [legacy user directory](https://github.com/openai/codex/blob/main/codex-rs/ext/skills/src/host_roots.rs) |
| OpenCode | `~/.config/opencode/skills/`, or `$XDG_CONFIG_HOME/opencode/skills/` when the variable is an absolute path | `~/.agents/skills/`, `~/.claude/skills/` | [OpenCode skills](https://opencode.ai/docs/skills/) |
| Antigravity (`agy`) | `~/.gemini/config/skills/` | `~/.gemini/antigravity-cli/skills/`, `~/.gemini/skills/` | [Antigravity customization discovery](https://antigravity.google/docs/customization-discovery?tab=cli), [repository investigation](harness-investigation-opencode-antigravity.md) |

## Steps

A sandbox can restrict the bridge probe, harness verification commands,
backups and edits of user-level configuration, skill installation, or writes
to the checker's user-state snapshot. When access is needed and authorized,
use the harness's normal permission or escalation mechanism for the specific
operation. Use the access granted to complete routine setup yourself. If an
operation requires access that is unavailable or denied, stop at the affected
step and report the operation, path if applicable, and error or denial.

1. **Check for active runs.** Ask the operator, unless they've already said, whether any robomate run is in progress on this machine. A user-level entry is loaded by every session of that harness, including a running agent's next resume. OpenCode also merges its global config into the `OPENCODE_CONFIG` file that older prepared runs pass. If a run is active, stop and confirm before changing anything.
2. **Take inventory.** Work out the environment: Linux, macOS, native Windows or WSL. Treat WSL as a separate machine here. Configure only the harnesses installed inside it, with a Linux path to a checkout on the WSL filesystem. Never share one checkout's `.venv` between Windows and WSL. For each harness, record whether its CLI (`claude`, `codex`, `opencode`, `agy`) is on `PATH`, and its `--version`. Skip MCP setup for absent harnesses and report them. Confirm `uv` is on `PATH`.
3. **Prepare the checkout.** In ROBOMATE_CHECKOUT, run `uv sync --locked --all-packages --compile-bytecode` so the bridge starts quickly on first launch. Don't edit, pull or switch branches in the checkout.

   If the error is anything other than a cache-permission failure, stop and
   report it immediately. This includes a lockfile mismatch, a dependency
   resolution error, or a network error. Never relock or edit `uv.lock`.

   For a cache-permission failure, create a writable temporary directory, set
   `UV_CACHE_DIR` to its absolute path for the command, and retry the same
   `uv sync --locked --all-packages --compile-bytecode`. An empty cache may require downloads. If
   the retry fails, including if the network blocks downloads, stop and report
   the error. Reuse the cache for the probe and baseline save as needed. Keep
   `UV_CACHE_DIR` in the command environment and out of the static harness
   entry. Remove the temporary cache after setup.
4. **List the bridge's tools.** From ROBOMATE_CHECKOUT, run:

   ```
   uv run --locked python scripts/check-mcp-tools.py --list
   ```

   The checker initializes the bridge in a temporary working directory, lists
   its tools, and prints the server info and tool list as JSON. It contacts no
   hub. Run the command with an outer time limit for the whole invocation
   (for example, five minutes for an already synced checkout) and a way to
   stop the process tree on your platform. If it gets stuck, cancel the command
   and confirm the checker and the `uv` and bridge processes it started have
   exited. If any remain, terminate only those processes and verify cleanup
   before retrying.

   Check the available output. If it identifies a recoverable environmental
   problem, address it with permitted access and retry. If a sandboxed probe
   hangs silently or fails without a clear cause, use the harness's normal
   permission mechanism for one diagnostic retry with additional access when
   authorized. Confirm cleanup before retrying and use the same time limit
   and cleanup plan. If the diagnostic retry succeeds, report that the original
   cause remains unconfirmed. If needed access is unavailable or denied,
   cleanup cannot be confirmed, the probe has a genuine failure, or the retry
   fails, report the blocker and available output. Proceed to config changes
   only once the probe exits successfully with the server info and full tool
   list.

   Expect the tool list to start with `join` and `whoami`, and to include worker tools (such as `await_assignment` and `submit_result`) and orchestrator tools (such as `assign_task` and `wait_for_event`). Use the list the probe actually returns.
5. **For each installed harness:**
   1. Find its user-level config, confirming the location and format in the official docs for the installed version.
   2. Back up the config file before changing it: copy it to `<file>.bak-robomate-<YYYYMMDD-HHMMSS>` next to the original. If the file doesn't exist yet, note that instead.
   3. If a `robomate` server already exists at any scope, show it. Leave exactly one user-level `robomate` entry, matching this spec. Report any project-scope `robomate` entries, but leave them alone. Don't touch other MCP servers, settings, comments or formatting: OpenCode configs may be JSONC with comments, so preserve them. Use the harness's own CLI (`claude mcp add` / `claude mcp remove`, `codex mcp add`) when it can express every setting. Otherwise, edit the file minimally.
   4. Verify. The file still parses. The harness's own listing shows the entry: `claude mcp get robomate`, `codex mcp list`, `opencode mcp list`, or the `agy` equivalent. Where a listing reports connection health, the server connects. A bridge outside a robomate worktree starts fine and only fails at `join`.
      If the listing cannot start the bridge because of a cache permission
      error, use the scoped permission process above to retry the listing.
   5. For Codex, also check that the launcher's override style merges into the entry. Run `codex -c 'mcp_servers.robomate.env.HUB_HARNESS="codex"' mcp list` (adjust the quoting for PowerShell). It must succeed. Without a base entry, it fails with `invalid transport in mcp_servers.robomate`.
6. **Install the skills.**
   1. Check each user skill directory in the table for names in `SKILL_INSTALLABLE`. Process shared destinations once. In the primary directory for each installed harness, install all entries marked `True`. In the other directories, address existing installs only. Leave unrelated skills alone.
   2. Confirm that each installable source directory contains `SKILL.md` before touching its destinations. Keep installable links that already resolve to the corresponding directory in ROBOMATE_CHECKOUT. Before replacing any other existing entry, including a broken link, move it to a uniquely named, dated backup outside all the directories harnesses scan. Move a symlink or junction itself and preserve its target. If the move fails, leave the original in place and report the error. For a retired entry, moving it to the backup completes its removal.
   3. Create the destination's parent directory if needed and link the individual skill directory to its absolute source path in the checkout used for `--project`. On Windows, use `New-Item -ItemType Junction -Path $destination -Target $source`, which works without administrator rights or Developer Mode. On POSIX, use `ln -s "$source" "$destination"`. A pull of the checkout updates linked skills along with the bridge.
   4. If the filesystem or permissions prevent creating the link, copy the source directory instead and report why. If the copy also fails, restore the backup if there was one and report the failure. Verify that the resulting link resolves to the source or that the copied `SKILL.md` matches the source.
7. **Save the tool baseline.** Run:

   ```
   uv run --locked python scripts/check-mcp-tools.py --save
   ```

   It records this checkout's tool names and input schemas in a user-state
   snapshot. If writing the snapshot requires access outside the sandbox, use
   the same scoped permission process above for the save command. Run with
   `--save` once to refresh an older baseline that has only names. The script
   checks Codex's approvals and checkout path, the static timeout settings in
   the harness table, and installed skill links and copies. It reports absent
   installable skills for information. Expect the final `OK:` and exit 0. If
   it lists a problem, fix it as in step 5 or 6 and run it again.
8. **Don't:**
   - start a robomate hub, run `robomate up` or `robomate submit`, or call `join`;
   - start an agent session with a prompt;
   - read any `*.robomate/` state or token directory;
   - add global auto-approval permissions beyond Codex's per-tool approvals for `robomate`;
   - commit anything.

## Report

Give a table with one row per harness: installed version, config file, action (added, replaced, unchanged or skipped), backup path, and verification result. Then give:

- the probed server version, tool count and tool list;
- each skill destination and its outcome (linked, copied, removed or unchanged), its backup path if applicable, and the reason for any copy or failure;
- any deviation from this spec that the current docs required;
- the check script's path and step 7's command without `--save`, written out in full for this machine's shell for use after a `git pull`;
- anything that needs the operator.

## For the operator, after setup (no action now)

- Run `scripts/start-run.py` from ROBOMATE_CHECKOUT itself, so the hub and the bridges run the same robomate code.
- Update ROBOMATE_CHECKOUT only when no robomate run on this machine is active. Every agent launch and resume starts a fresh bridge from it, and a hub doesn't detect a bridge from a different robomate version.
- After a `git pull` of ROBOMATE_CHECKOUT, with no run active, run the check command from the report. It starts the bridge, which also syncs the checkout's `.venv`.
  - `OK` (exit 0) means the tool and setup checks passed.
  - `RE-RUN` (exit 1) means the checker found a tool, config or skill problem. Rerun this prompt. It saves a new baseline at the end.
  - Exit 2: the bridge didn't start, or there's no baseline. Read the output.
- Rerun setup when this prompt changes to apply any new settings.

The checker audits Codex's static entry, OpenCode's global JSON/JSONC entries
(and `OPENCODE_CONFIG` when set), and Antigravity's global MCP entry. It checks
client timeout units and rejects `HUB_MCP_TIMEOUT_S` values that overstate the
real client budget. It reads each file separately; project/plugin/managed
merges and inline overlays still need to be checked in their client. Config
locations and JSONC syntax follow the [OpenCode config documentation](https://opencode.ai/docs/config/);
Antigravity's seconds, zero/default and negative/unlimited timeout settings
follow its [MCP documentation](https://antigravity.google/docs/mcp).
