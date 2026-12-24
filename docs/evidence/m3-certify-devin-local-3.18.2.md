# M3 certification evidence: Devin Local in Devin Desktop 3.18.2 (native Windows)

Lane 4 attempt for #663, 2026-12-23. The operator pasted the join line and answered Devin's permission prompts, and an assistant session drove the rest. **Status: attempted, not certified.** Every check in the live run passed, but the certifier recorded the attempt as failed because it couldn't delete its scratch folder.

## Host and versions

- Windows 11 (`Windows-11-10.0.26300-SP0`), x64 (AMD64). The certifier doesn't record the architecture; it was read from the same machine after the attempt.
- Devin Desktop 3.18.2, which bundles `devin` 3000.18.2. The separately installed Devin CLI is 3000.11.3, and that is the "shared install version" in the report.
- gh 2.97.0, glab 1.120.0, uv 0.12.18, git 2.48.1.windows.1, Python 3.12.5.
- The scratch hub ran natively, from a Windows checkout of robomate 0.4.0 at `2a1a788495fe`, a commit of this change before a rebase.

## Attempt

| Field | Value |
|---|---|
| Attempt | `4563bf8c027b45d3957b88c28e3752cd` |
| Mode | `desktop` |
| Model / provider | `swe-2-flash-medium` / `cognition`. The Desktop menu shows "SWE-2 Flash Medium" |
| Grant profile | `devin-local-windows-v1`: default permission mode, not bypass. The operator allowed robomate's MCP calls for the session, and the probe command when asked |
| Token probe | `guide-only` |
| GitLab host | `gitlab-box.local` |

```powershell
robomate certify devin --mode desktop --frontend-version 3.18.2 --provider cognition `
  --model swe-2-flash-medium --grant-profile devin-local-windows-v1 `
  --token-probe guide-only --gitlab-host gitlab-box.local
```

| Check | Result |
|---|---|
| Install audit, join, linked worktree identity | Passed |
| Question timeout, then retry | Passed |
| 100 s idle holds | Passed; 15 assignment timeouts, each retried |
| 210 s command | Passed; 8 heartbeats, largest gap 30.072 s |
| GitHub and GitLab authentication | Passed |
| Linked worktree commit and push to the disposable origin | Passed (`11d714b9805e`) |
| Cycles | 3 over 1880.94 s |
| Tool errors, transport retries | 0, 0 |
| Release | Acknowledged |
| Scratch folder removal | **Failed** |

The report's result is `failed`, 0 of 1 counted attempts, with `PermissionError during the endurance gate`.

## Where it failed

After the release, the certifier retries deleting the scratch folder for 30 s. Devin Desktop still had that folder open as its workspace, so Windows refused. The folder could be deleted once Desktop was closed. A desktop client keeps its workspace open after its turn ends, so an attempt passes only if the operator closes the window within those 30 s.

## User entry

The existing user entry in `%APPDATA%\devin\mcp_config.json` reached Devin Local without a change. The certifier's variables were set in the environment that started Desktop, and they reached the bridge. The bridge also started in the opened worktree.

## Not fixed here

- The certifier counts a passed run as failed when only the scratch cleanup fails.

## Not covered

Three-attempt certification, unattended permissions, session recovery, holds over 100 s, and other operating systems.
