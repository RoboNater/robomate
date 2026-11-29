#!/usr/bin/env bash
# run-opencode.sh TRIAL HUB PORT TIMEOUT_MS|default (worker NAME T | orch NAME T...)
# OpenCode 2.4 or later only: the runner reads `opencode --version` and exits 2 for an older
# client. Config isolation: XDG_CONFIG_HOME is the trial's own directory, so the operator's
# global opencode.jsonc and its static robomate entry are not read. The login in
# XDG_DATA_HOME is. OC_MODEL picks the model. With final settings the entry advertises
# HUB_MCP_TIMEOUT_S=1900 and mode headless.
. "$(dirname "$0")/common.sh"
trial=$1; hub=$2; port=$3; tt=$4
shift 4
# Check the version before creating the trial: 1.x is deprecated (#746) and rejects the 2.x
# flags and config layout. Compare numerically, so 2.10 is later than 2.4.
version=$(opencode --version 2>/dev/null || true)
if [[ $version =~ ^opencode\ v([0-9]+)\.([0-9]+) ]]; then
  major=${BASH_REMATCH[1]} minor=${BASH_REMATCH[2]}
else
  major=0 minor=0
fi
if [ "$major" -lt 2 ] || { [ "$major" -eq 2 ] && [ "$minor" -lt 4 ]; }; then
  printf 'run-opencode.sh needs OpenCode 2.4 or later; found: %s\n' "${version:-no version}" >&2
  printf 'OpenCode 1.x is deprecated; install 2.4 or later.\n' >&2
  exit 2
fi
trial_dir "$trial"
mkdir -p xdg-config/opencode work
if [ "$tt" = default ]; then tline=""; else
  tline=", \"timeout\": {\"startup\": $tt, \"catalog\": $tt, \"execution\": $tt}"
fi
cat > xdg-config/opencode/opencode.json <<J
{"\$schema": "https://opencode.ai/config.json", "snapshots": false,
 "mcp": {"servers": {"robomate": {"type": "local",
   "command": ["uv", "run", "--locked", "--project", "$SMOKE_CLONE", "robomate", "mcp", "--harness", "opencode"],
   "environment": {"ROBOMATE_HUB_URL": "http://127.0.0.1:$port",
                   "ROBOMATE_TOKEN_FILE": "$(hub_token "$hub")",
                   "SCRATCH_PROGRESS_LOG": "$d/progress.log",
                   "HUB_TELEMETRY_LOG": "$d/bridge-telemetry.jsonl"$(final_wait_env headless)},
   "disabled": false, "codemode": false$tline}}}}
J
"$HERE/prompt.sh" "$@" > prompt.txt
echo "start $(date -u +%FT%TZ) timeout_ms=$tt" > timing.txt
# --standalone keeps the background service from ignoring the trial's config, and 2.x rejects
# --dir: the working directory is the session directory, so run from work/ and write through $d.
cd work || exit 1
XDG_CONFIG_HOME=$d/xdg-config opencode run --standalone --auto \
  -m "${OC_MODEL:-opencode-go/deepseek-v4.1-flash}" --format json --print-logs "$(cat "$d/prompt.txt")" \
  < /dev/null > "$d/out.jsonl" 2> "$d/err.txt"
echo "exit $? $(date -u +%FT%TZ)" >> "$d/timing.txt"
