# Lane 4 live checks: #664, #946 and #1032 (2026-12-22)

Operator-authorized, assistant-run session under WSL2 (Ubuntu 24.04.2 LTS, kernel 6.18.58.1), with the Windows checks on native Windows 10.0.26300. The runs used the disposable `RoboNater/robo-agents-sandbox` repository. Run IDs carry the UTC date, 2026-12-23.

| Issue | Outcome |
|---|---|
| #664 Work left running after a tree kill | Devin passes on Linux and native Windows. All five harnesses are now measured on both hosts |
| #946 Bridge revision mismatch warning | All three items pass |
| #1032 Claude Code post-run review reads run evidence | The strict Linux `jq` check passes |

## #664: Devin process trees

Devin ran a heartbeat command in the foreground of a disposable worktree. It was stopped after at least five beats and inspected 10 s and 30 s later.

| Host | Stop | Beats at stop / +10 s / +30 s | Survivors at +10 s / +30 s |
|---|---|---|---|
| Linux, 3000.18.2 | Process-group kill alone, for comparison | 5 / 15 / 35 | 1 / 1 |
| Linux, 3000.18.2 | Shipped stop, which also ends collected descendants | 5 / 5 / 5 | 0 / 0 |
| Native Windows, 3000.11.3 | Shipped stop: `start_in_job`, then `stop_named_job` | 7 / 7 / 7 | 0 / 0 of 9 |
| Native Windows, 3000.11.3, second recording (2026-12-23) | Same shipped stop | 12 / 12 / 12 | 0 / 0 of 9 |

- **Linux executable:** the runs started the pinned binary `~/.local/share/devin/cli/_versions/3000.18.2/bin/devin` through a symlink in a test folder. A default install resolves to `~/.local/bin/devin`, a symlink to `_versions/current/bin/devin`.
- **Windows executable:** `%LOCALAPPDATA%\devin\cli\bin\devin.exe`, launched by that path.
- **Linux tree:** `devin` starts `devin acp --process-model=in-process`, which runs the agent and starts `robomate mcp` and the tool shell. The shell has its own session, so a process-group kill alone misses it.
- **Windows tree:** the second recording saved arguments and parent process IDs. The launched `devin.exe -p` started `devin.exe acp`. That process started `robomate.exe mcp` (the bridge) and the `pwsh.exe` tool shell, which ran the heartbeat script. The other processes were `conhost.exe` and the `python.exe` processes under the bridge and the tool shell.
- **Model loop on Windows:** it ran in `devin.exe acp` (process 35096). Devin writes one log per process, and both logs from this recording were kept:
  - The parent (29912) started the ACP process and set up its connections, including one to Devin's cloud service. It logged nothing after 13:09:44.75 UTC.
  - The ACP process received the `session/prompt` request at 13:09:44 and saved the conversation's messages. It approved the `exec` tool call at 13:09:46 and started the PowerShell command at 13:09:49. At 13:10:00 it saved another message and approved a follow-up `get_output` call. The logs don't record the model requests themselves.
  - No Devin process existed before the launch, outside the tree during it, or after the stop.
- **Host daemon:** none took part on either host. Devin's daemon mode (`--process-model=daemon`) wasn't tested.

The other four harnesses were measured earlier:

- **Linux:** Claude Code, Codex and OpenCode passed in [session 1](lane4-session1-gitlab-box-20261207.md#664-linux-process-trees-after-the-tree-kill). AntiGravity's tool shell survived the kill there. It passed in [session 1b](lane4-session1b-gitlab-box-20261212.md) after #879 added the descendant stop.
- **Native Windows:** all four passed in [session 2](lane4-session2-windows-20261215.md).

No measured launch put its work in a host-wide daemon, and nothing kept acting after the shipped stop. There is no conversation to cancel through a daemon and no known limit to document for these launch modes.

## #946: Bridge revision mismatch

Run `20261223_1023631a` had a deliberate skew. The hub ran from `53d256998045c4816ea1e3cb0b375ab76ff0836e`, and all three bridges ran the installed `f567972a9e838304452962b6e223cecbf443b643`.

| Item | Observed |
|---|---|
| `manifest.json` | `bridges.alice`, `bridges.bob` and `bridges.charlie` each record revision `f567972a…`; `git_revision` is `53d25699…` |
| `hub.log` | A `bridge revision mismatch` warning for alice's join and for bob's and charlie's registrations |
| Join payload | `bridge_compatibility.warning` was set in the joins of alice (Claude Code) and charlie (Codex). Bob's Devin payload wasn't inspected |

The hub log line reads:

```text
Worker charlie registration: bridge revision mismatch (bridge f567972a9e838304452962b6e223cecbf443b643, hub 53d256998045c4816ea1e3cb0b375ab76ff0836e). Ask the operator to verify the bridge install matches the hub
```

The result schemas matched, so `status` stayed `compatible` and the run finished normally.

## #1032: Strict Linux post-run review

Claude Code 2.1.357 (`claude-haiku-5-5`) reviewed run `20261223_ab5c6fd0` with robomate `f567972a9e838304452962b6e223cecbf443b643`. Both reviews recorded `isolation: strict` and `sandbox_check: passed`.

| Review | `jq` on run evidence | Denied commands | Outcome |
|---|---|---|---|
| First | Not used, so it doesn't count | 0 | `completed` |
| Rerun | `jq -c 'select(.tool=="submit_result")'` on the alice, bob and charlie bridge logs; all allowed | 0 | `completed` |

The rerun's prompt asked for those three queries, because the default prompt hadn't led the reviewer to use `jq`. The issue's optional standalone reproduction wasn't run.
