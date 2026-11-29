# Sourced by every script here. IDLE_WAITS_SCRATCH is the directory setup-smoke.sh made.
: "${IDLE_WAITS_SCRATCH:?set IDLE_WAITS_SCRATCH to the directory setup-smoke.sh made}"
# shellcheck source=/dev/null
. "$IDLE_WAITS_SCRATCH/env.sh"
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

hub_token() { echo "$SMOKE/robomate-long.robomate/$1/token/token"; }

# Final settings (#776): with IDLE_WAITS_FINAL_SETTINGS=1 the generated entry advertises
# the shipping budget and launch mode, so the hub negotiates the shipped hold instead of
# clamping explicit and omitted timeout_s values to the 100 s fallback. These helpers print
# the JSON members that go inside an entry's env object, and print nothing otherwise.

# final_wait_env [MODE]: advertise HUB_MCP_TIMEOUT_S=1900, and MODE when given.
final_wait_env() {
  [ "${IDLE_WAITS_FINAL_SETTINGS:-0}" = 1 ] || return 0
  printf ', "HUB_MCP_TIMEOUT_S": "1900"'
  [ -z "${1:-}" ] || printf ', "HUB_HARNESS_MODE": "%s"' "$1"
}

# cc_server_extra: the member after the Claude Code entry's env object. A set
# CC_SERVER_EXTRA replaces the shipped timeout, so the entry never has two timeout keys.
cc_server_extra() {
  if [ -n "${CC_SERVER_EXTRA:-}" ]; then
    printf '%s' "$CC_SERVER_EXTRA"
  elif [ "${IDLE_WAITS_FINAL_SETTINGS:-0}" = 1 ]; then
    printf ', "timeout": 1900000'
  fi
}

# trial_dir TRIAL: make and enter $SMOKE/trials/TRIAL, print its path in $d.
trial_dir() {
  d=$SMOKE/trials/$1
  mkdir -p "$d"
  cd "$d" || exit 1
}

# hub_dirs: the scratch clone and its hub worktrees. Agents that join get worktrees of their
# own under robomate-long.robomate/, which are not hubs.
hub_dirs() {
  git -C "$SMOKE_CLONE" worktree list --porcelain | sed -n 's/^worktree //p' | grep -v '\.robomate/'
}
