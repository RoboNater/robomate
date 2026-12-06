# Isolated smoke hub (#737)

How to run the isolated smoke run that
[`guides/worker.md`](../../guides/worker.md) allows for this repository's own
hub and CLI entry points. The guide's limits govern; this page shows the
scripts that satisfy them. The run never touches the run hub, its
`.robomate/`, the machine's `hubs.json` and operator credential, or another
agent's process.

## Prepare an isolated checkout and state

Use a temporary directory outside the worktree. `robomate up` keeps its state
beside the checkout it runs in (`<checkout>.robomate/<hub>/`), so run it from a
temporary checkout, not your workspace. The checkout needs an origin remote
with `origin/HEAD` set; a GitHub-origin clone is preferred so the forge gate
binds as in production. A local-path clone serves with forge `unknown` (unbound
gate).

```sh
S=$(mktemp -d)
git clone <github-url> "$S/smoke"     # or: git init, add origin, set origin/HEAD
R=<robomate entry>                    # for example, <checkout>/.venv/bin/robomate
```

Set the smoke environment in the same shell, and unset the run's identity:

```sh
export HUB_STATE_DIR="$S/state"
mkdir -p "$HUB_STATE_DIR"
export ROBOMATE_OPERATOR_TOKEN_FILE="$S/state/operator-token"
export XDG_STATE_HOME="$S/xdg-state"
export XDG_CONFIG_HOME="$S/xdg-config"
unset ROBOMATE_HUB_URL ROBOMATE_TOKEN ROBOMATE_TOKEN_FILE ROBOMATE_HUB_ID \
  ROBOMATE_LAUNCH_HUB_CHECKOUT AGENT_NAME OPENCODE_CONFIG_CONTENT \
  HUB_TELEMETRY_LOG HUB_HARNESS HUB_HARNESS_VERSION HUB_HARNESS_MODE \
  HUB_MODEL HUB_PROVIDER HUB_EFFORT
```

`robomate up` and `down` keep their state beside the checkout whatever
`HUB_STATE_DIR` says, so the temporary checkout holds it; the variable is still
set so nothing falls back to a run location. The isolated `XDG_CONFIG_HOME`
hides `gh`'s login, so the forge-bound `robomate submit` preflight cannot read
repository settings; queue statements with a credential-free route instead
(see the worker guide).

## POSIX

`robomate up` serves in the foreground until the hub stops. Start it in the
background with its output in the smoke directory, wait for `running at` with a
bounded poll, run the checks, and stop it from the same environment. Install
the `down` trap first, and run the whole sequence as one script (`bash <file>`
with `set -euo pipefail`): some harnesses give each shell call its own network
or process lifetime, so a hub started in one call cannot be reached from the
next.

```sh
set -euo pipefail
trap '"$R" down' EXIT
"$R" up --port <port> > "$S/up.log" 2>&1 &
for i in $(seq 1 60); do grep -q 'running at' "$S/up.log" && break; sleep 0.5; done
grep 'running at' "$S/up.log"
"$R" status --brief
```

## Windows/PowerShell

```powershell
$ErrorActionPreference = 'Stop'
try {
  Start-Process $R -ArgumentList 'up','--port','<port>' -RedirectStandardOutput "$S/up.log" -RedirectStandardError "$S/up.err" -NoNewWindow
  for ($i = 0; $i -lt 60 -and -not (Select-String 'running at' "$S/up.log" -Quiet); $i++) { Start-Sleep -Milliseconds 500 }
  if (-not (Select-String 'running at' "$S/up.log" -Quiet)) { throw 'hub never reached running at' }
  & $R status --brief
  if ($LASTEXITCODE -ne 0) { throw "status failed with $LASTEXITCODE" }
} finally { & $R down }
```

Use a port of the smoke hub's own, never the run hub's. Report the commands,
state directory, port and confirmation that it was stopped in the task result.
A `git init` checkout needs `git remote add origin <github-url>` plus
`git symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/main`; a
checkout with no origin or with `origin/HEAD` unset fails fast instead of
serving.
