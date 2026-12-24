# M3 certification evidence: Cline 4.1.30 (native Windows)

Lane 4 attempts for #663, 2026-12-23. The operator pasted the join line, and an assistant session drove the rest. **Status: attempted, not certified.** The one live attempt failed in its third cycle, when Cline ended the turn itself.

## Host and versions

- Windows 11 (`Windows-11-10.0.26300-SP0`), x64 (AMD64), VS Code 1.151.1. The certifier doesn't record the architecture; it was read from the same machine after the attempts.
- Cline is installed in a named VS Code profile only. It updated itself from 3.82.0 to 4.1.30 between the two attempts below.
- gh 2.97.0, glab 1.120.0, uv 0.12.18, git 2.48.1.windows.1, Python 3.12.5.
- The scratch hub ran natively, from a Windows checkout of robomate 0.4.0.

## Attempts

| Attempt | robomate | Result |
|---|---|---|
| `aff50e18af4940f3a393118fa1259f16`. The report says version `unknown`; the VS Code profile's extension list showed 3.82.0 | `6acf8efce63b` | Setup failure before a hub started: `Could not identify the installed harness or Desktop frontend version` |
| `3a9a7f147e6b4fabb5de67015339e4b8`. The certifier detected 4.1.30 | `2a1a788495fe`, a commit of this change before a rebase | Failed: `Endurance cycle 3 did not finish` |

The live attempt used:

| Field | Value |
|---|---|
| Mode | `ide` |
| Model / provider / effort | `muse-ember-1.1` / `opencode-go` / `xhigh` |
| Grant profile | `cline-windows-autoapprove-v1`: Cline's auto-approve on for reads and edits in the workspace, commands, browser and MCP |
| Token probe | `guide-only` |
| GitLab host | `gitlab-box.local` |

```powershell
robomate certify cline --mode ide --provider opencode-go --model muse-ember-1.1 --effort xhigh `
  --grant-profile cline-windows-autoapprove-v1 --token-probe guide-only --gitlab-host gitlab-box.local
```

| Check | Result |
|---|---|
| Install audit, `worker` skill load, join, linked worktree identity | Passed |
| Question timeout, then retry with the same question | Passed |
| 100 s idle hold | Passed |
| Cycle 2, a 210 s foreground command | Passed |
| Idle wait before cycle 3 | **Stopped.** Four 100 s waits returned, and Cline refused the fifth call |
| Cycle 3: forge logins, commit and push | Not reached |
| Release | Issued during cleanup; the report marks its acknowledgement unverified |
| Tool errors | **1.** The report gives only the count, so which call failed is unknown |
| Scratch folder removal | **Failed.** The report gives no cause |

## Where it stopped

Cline 4.1.30 ends a turn at the fifth identical tool call in a row:

> Detected 5 consecutive identical calls to `robomate__await_assignment`; stopping to avoid a loop.

A robomate worker waits by repeating `await_assignment` with the same arguments. At the 100 s hold, a Cline worker therefore stops after about seven idle minutes. The threshold is a default in the extension's code (`hardThreshold: 5`), and no user setting for it was found there. Cline's message also says it "ran into 6 errors in a row"; the certifier counts only errors that reach robomate's tools. The operator sent Cline no further message, so the attempt records the unassisted result.

The bridge outlives the turn. It kept sending heartbeats for over 20 minutes after Cline stopped, so the hub still showed the worker as live. The attempt ended on the cycle's own deadline.

Untested ways around the guard: a hold long enough to need fewer calls, since Cline accepts an MCP timeout of up to 3600 s, or a `timeout_s` that changes between calls.

## Settings and rules paths

| Item | Cline 3.82.0 | Cline 4.1.30 | Basis |
|---|---|---|---|
| MCP settings | `globalStorage/saoudrizwan.claude-dev/settings/` in the VS Code user directory | `~/.cline/data/settings/`, or `CLINE_MCP_SETTINGS_PATH` when set | Both files seen; 4.1.30 migrated the entry itself |
| Entry form | Flat | Launch fields under `transport`; the flat form still loads. With both, Cline launches the nested one | Nested form seen in the settings file, and it launched the bridge. The rest: extension code |
| Bridge environment | 12 fixed variables plus the entry's `env` | Same | Extension code; live on 4.1.30 with `env` and `cwd` in the entry |
| MCP approval | Global switch and the entry's `autoApprove` | Global switch only | Extension code. The global switch was on for the attempt |
| Per-server timeout | The installer writes `timeout: 120` | The migrated entry kept `timeout: 120` | Value seen in the settings file before the attempt. That Cline applies it to each call: extension code. No call came near 120 s, so the limit was not tested |
| User rules | `Cline/Rules` in the Windows Documents folder, which may be redirected | `~/.cline/rules`, `~/Documents/Cline/Rules`, and the OneDrive Documents folder | Extension code only |
| User skills | `~/.cline/skills`, `~/.agents/skills` | Same | Extension code. The `worker` skill loaded on 4.1.30, and Cline didn't record from where. `~/.agents/skills` is inferred: it held the skill, `~/.cline/skills` did not exist, and the scratch repository was empty |

Two consequences for setup:

- The certifier's variables can't be exported before VS Code starts. For the attempt they went into the entry's `env`, with `cwd` set to the scratch worktree, after the install audit and before the join. The portable entry was restored afterwards.
- The portable entry has no `cwd`, so the bridge doesn't start in the IDE's worktree. An ordinary join with the portable entry alone was not tried.

## Defects found

1. `robomate install` and `certify` couldn't see Cline in a named VS Code profile, and reported `code is not on PATH`. Fixed in this change.
2. robomate accepted only Cline 3.x, and read a migrated entry as having no command. Fixed in this change.
3. robomate required `autoApprove` on Cline 4.x, which ignores it. Fixed in this change, after the attempt.
4. Not fixed: the loop guard, the live status after the turn ends, and the missing worktree in the portable entry.

## Not covered

Three-attempt certification, forge checks from Cline, continuing after the stop, session recovery, the 120 s timeout, `--with-rules`, remote and WSL extension hosts, and Linux.
