# Harness certification

The [MVP certification gate](mvp-spec.md#93-certification--robomate-certify-harness)
applies to the exact harness release, OS, mode, model/provider and permission
configuration in the evidence. The tier column records the target tier from
[§9.4](mvp-spec.md#94-tiers). Earlier setup and permission measurements are
listed below. Scripted fixture runs exercise the certifier itself.

| Harness | Exact version | OS | Execution mode | Observed grant profile | Target tier | Certification | Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Claude Code | 2.1.337 | Linux | Joined launcher | Shell sandbox with token-directory read deny, uv/gh cache writes, and the narrow `robomate forge*` command exclusion for a non-GitHub origin | MVP | Unverified | [Sandbox grant measurement](user-guide.md#linux-sandbox-grants) |
| Codex | 0.174.0 | Linux | Joined launcher | Workspace-write with scoped Git roots, uv/gh cache writes, guide-only token read boundary | MVP | Unverified | [Sandbox grant measurement](user-guide.md#linux-sandbox-grants) |
| Claude Code | 2.1.337 | Linux | Print | `claude-code-linux-sandbox-v3`: shell sandbox with token-directory read deny, uv/gh cache writes, and `excludedCommands: ["robomate forge*"]` | MVP | **Certified** (3/3, 2026-12-13) | [gitlab-box evidence](evidence/m3-certify-claude-code-2.1.337.md) |
| Codex | 0.174.0 | Linux | Headless | `codex-linux-workspace-write-v2`: workspace-write with scoped Git roots and uv/gh cache writes, guide-only token read boundary | MVP | **Certified** (3/3, 2026-12-12) | [gitlab-box evidence](evidence/m3-certify-codex-0.174.0.md) |
| Codex | 0.175.0 | Native Windows | Headless | codex-windows-workspace-write-v1: Windows unelevated workspace-write with scoped Git roots and uv/gh cache writes, loopback Smart HTTP disposable origin, guide-only token read boundary | MVP | **Certified** (3/3, 2026-12-15) | [Native Windows evidence](evidence/m3-certify-codex-0.175.0-windows.md) |
| OpenCode | 2.4.1 | Linux | Headless standalone | Filesystem tool token-directory deny, shell boundary guide-only | MVP | Unverified | [OpenCode 2.x observations](harness-investigation-opencode-antigravity.md), [grant measurement](https://github.com/RoboNater/robomate/issues/711) |
| OpenCode | 2.4.2 | Linux | Headless standalone | `opencode-linux-standalone-v1`: filesystem tool token-directory deny, shell boundary guide-only | MVP | **Certified** (3/3, 2026-12-07) | [gitlab-box evidence](evidence/m3-certify-opencode-2.4.2.md) |
| OpenCode | 2.4.2 | Native Windows | Headless standalone | Filesystem tool token-directory deny, shell boundary guide-only | MVP | Unverified | [Native Windows measurement](https://github.com/RoboNater/robomate/issues/711) |
| AntiGravity CLI | 1.2.7 | See investigation | CLI | Early bridge observation. Current launcher token boundary is guide-only. | MVP | Unverified | [Early investigation](harness-investigation-opencode-antigravity.md) |
| AntiGravity CLI | 1.5.25 | Linux | Headless | `antigravity-linux-skip-permissions-v1`: skip-permissions, guide-only token read boundary | MVP | **Certified** (3/3, 2026-12-07) | [gitlab-box evidence](evidence/m3-certify-antigravity-1.5.25.md) |
| Devin CLI | 3000.18.2 | Linux | CLI | `devin-linux-dangerous-v1`: dangerous mode, guide-only token read boundary | MVP if certified | Unverified (1 of 3 attempts passed, 2026-12-22) | [Devin evidence](evidence/m3-certify-devin-3000.18.2.md) |
| Devin CLI | 3000.11.3 | Native Windows | CLI | Dangerous mode, guide-only token read boundary | MVP if certified | Unverified (join and stop checks only) | [Devin evidence](evidence/m3-certify-devin-3000.18.2.md) |
| Devin Local | Desktop 3.18.2 | Native Windows | Desktop | `devin-local-windows-v1`: default permission mode with robomate MCP allowed for the session, guide-only token read boundary; shared CLI install | MVP if certified | Unverified (1 attempt, 2026-12-23: all checks passed, then recorded as failed on scratch cleanup) | [Devin Local evidence](evidence/m3-certify-devin-local-3.18.2.md) |
| Cline | 4.1.30 | Native Windows | IDE | `cline-windows-autoapprove-v1`: auto-approve for workspace reads and edits, commands and MCP, guide-only token read boundary | MVP if certified | Unverified (1 live attempt, 2026-12-23: failed when Cline's loop guard ended the turn) | [Cline evidence](evidence/m3-certify-cline-4.1.30.md) |
| Devin Cloud | Unverified | Cloud | Cloud | Unverified | Post-MVP | Unverified | [MVP tiers](mvp-spec.md#94-tiers) |
| RooMote | Unverified | Cloud | Cloud | Unverified | Post-MVP | Unverified | [MVP tiers](mvp-spec.md#94-tiers) |

A [real run with an OpenCode orchestrator](evidence/m3-non-claude-20261223_ab5c6fd0.md)
completed on the joined path. It isn't a certification attempt.

## Run a certification attempt

Install the harness and its portable user-level MCP entry and skills with
[robomate install](user-guide.md#configure-the-mcp-bridge). Have Python 3, Git,
and working `gh` and `glab` logins in the harness environment. A Git push
uses local transport to a disposable bare origin. The forge authentication
probes use read-only API calls to GitHub and the configured GitLab host.

```sh
robomate certify codex --mode headless --provider openai --model gpt-6-sol \
  --grant-profile codex-linux-workspace-write-v1 --token-probe guide-only
```

Use a stable grant-profile identifier that refers to the exact settings you
apply. Change it when any of those settings change. Select `shell-deny` for a
shell-level read deny, `file-deny` for a harness file-tool read deny, or
`guide-only` when the read boundary is documented in the guide. The deny probe
uses a synthetic file. Apply the same selected rule to it as to the hub token
directory, keeping the bridge's token read and telemetry write available.
Use `--gitlab-host` for a configured host other than `gitlab.com`.
For Devin Local, use `--mode desktop --frontend-version <version>` and start
Devin Local with the shared install, from an environment that has the printed
variables. Close its window within 30 seconds of the release, or the scratch
cleanup fails the attempt.
Cline gives its MCP servers only a few environment variables. After the install
audit, put the printed variables in the robomate entry's `env` and the scratch
worktree in its `cwd`, and restore the entry after the attempt.

The command prints the scratch worktree and environment for the MCP server.
Start the selected harness in that worktree, apply the exact grant profile
and environment, and paste the join line. Leave the harness running through
release. The gate observes at least three completed assignments over at least
30 minutes, including a full idle hold for the mode. Record any intervention or
provider error you observe alongside the report when publishing evidence.

Reports are saved under `certify/` in robomate's native user state directory,
normally `~/.local/state/robomate/` on POSIX or
`%LOCALAPPDATA%/robomate/` on Windows. The report counts setup failures
separately. Certification requires three valid attempts with three passes on
the same tuple. Use `--new-batch` after correcting a counted failure, and
preserve the earlier reports. Add versioned outcomes and evidence links to
the table above when publishing certification.

### Co-located or private GitLab hosts

Claude Code's Linux sandbox proxy refuses a GitLab host that resolves to
loopback, a link-local address or one of the machine's own interfaces, even
when it is in `sandbox.network.allowedDomains`, so Cycle 3's `gitlab_auth`
fails with `deny network-outbound <host>:443`. Keep `certification-probe.py`
and a `shell-deny` canary inside the sandbox and add only the robomate-owned
command to the settings used for the attempt:

```json
{"sandbox": {"excludedCommands": ["robomate forge*"]}}
```

Run `robomate forge auth-check --forge gitlab --host <host> --output
certification-gitlab-auth.json` as its own top-level command in Cycle 3; the
probe consumes that bounded record and otherwise falls back to `glab`. Chained
commands return to the sandbox, and `denyRead` on the hub token directory stays
in force for every sandboxed command. `robomate forge*` is the measured match
on `2.1.337`; `robomate forge`, `robomate forge:*`, `robomate forge *` and
`robomate` did not match. The measured behaviour is a plain string prefix, so
it also matches top-level robomate subcommands whose names start with `forge`.
The only one is the operator-only `robomate forget` (#1034): it now refuses to
run with a launched agent's environment present (`ROBOMATE_HUB_ID`,
`ROBOMATE_HUB_URL`, `ROBOMATE_TOKEN*`, `ROBOMATE_LAUNCH_HUB_CHECKOUT` or
`AGENT_NAME`) before reading or writing the registry. Its audit: it reads
machine `hubs.json` and `hub.json` files (never token contents) and modifies
the registry, a stopped hub's `hub.json`, and its `up.lock`; it refuses live
hubs and deletes no state, reports or tokens. A CLI hygiene test derives the
top-level subcommand set from the CLI parser producers and fails on any new
`forge`-prefixed overlap beyond this reviewed, guarded one. The live
Claude Code `2.1.337` probe of whether `robomate forget` actually escapes the
sandbox is tracked on
[#1035](https://github.com/RoboNater/robomate/issues/1035) and is not required
for this guard; narrower patterns such as `"robomate forge auth-check*"` have
no measured evidence yet.

The joined-agent launcher adds this exclusion when
the origin host is not `github.com`. The utility is a stepping stone toward
hub-brokered forge credentials
([#404](https://github.com/RoboNater/robomate/issues/404)).

## Hub token read controls

The MCP bridge reads the token on behalf of each joined agent. Workers and
orchestrators follow the guide boundary on every harness. The launcher
controls measured so far are recorded here.

| Harness | Launcher control and limits |
| --- | --- |
| Claude Code | Sandbox `denyRead` hides the token directory from sandboxed shell commands. The bridge runs outside that sandbox. Native Windows sandbox availability varies. **Ask:** the launcher also adds a file-tool read deny. For legacy state, it denies only the token file so the run evidence stays readable. |
| Codex | The token boundary is guide-only with the launcher's `workspace-write` settings, whose roots control writes. **Ask:** interactive resume and fork receive those same workspace-write roots and network access. The launcher warns that it supplies no token read deny. [Codex 0.170.0 configuration schema](https://github.com/openai/codex/blob/rust-v0.170.0/codex-rs/core/config.schema.json) |
| OpenCode | **2.x:** headless starts and resumes launch with `--standalone` and an ordered `agents.<name>.permissions` array that denies `external_directory` (`*`) and outside/traversal paths for filesystem tools (`read`, `edit`, `write`, `glob`, `grep`, `list`), allows the assigned roots, re-appends inherited filesystem `deny`/`ask` rules after the root allows while dropping broad, leading-wildcard, and outside-root allows, and appends `external_directory` and `read` denies for the token directory. Absolute and relative token-directory reads were denied on Linux (`2.4.1`) and native Windows (`2.4.2`), including with a synthetic token directory inside an allowed root. On 2.x, `external_directory` applies to the shell's working directory and parsed directories, not to file arguments such as `cat /path` (verified live on `2.4.1`), and robomate's 2.x policy configures no `shell` path check — shell commands retain OS access. Built-in outside-path reads (such as tool-output files outside assigned roots) are intentionally denied by `read /*`, matching 1.x's boundary, while the `skill` tool itself remains allowed. **OpenCode 1.x is deprecated:** kept in the code but not tested, not fixed, and not covered by acceptance runs; use OpenCode 2.x — see [OpenCode version support](user-guide.md#opencode-version-support), [#518](https://github.com/RoboNater/robomate/issues/518). **1.x:** adds `read` and `external_directory` denies for the token directory after inherited read rules and launcher directory allows (shell path checks are best effort and shell processes retain OS access). Interactive launches use the harness's configured permissions. **Ask:** the launcher switches off the hub server and sets the interactive permission mode. It supplies no token read deny or OS-level shell sandbox. OpenCode's tool policy controls approvals, and the shell runs with the host user's access. [OpenCode shell tool](https://opencode.ai/docs/tools/#shell). See [#711](https://github.com/RoboNater/robomate/issues/711) for the Windows evidence. |
| AntiGravity | The launcher uses the run's `--dangerously-skip-permissions` mode and supplies no per-launch token-directory deny. Antigravity documents user-configured `read_file` deny rules. [Antigravity CLI permissions](https://antigravity.google/docs/cli-permissions) |
| Devin CLI | The launcher uses the run's `dangerous` mode and supplies no per-launch token-directory deny. The guide supplies the boundary for this mode. [Devin CLI investigation](harness-investigation-devin-cli.md) |
