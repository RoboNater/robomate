#!/usr/bin/env bash
# robomate setup — runs inside MSYS2 UCRT64 (or Git Bash with standalone uv).
# Called by the NSIS installer or run standalone.
#
# Environment variables (set by NSIS or the caller):
#   ROBOMATE_SOURCE   git URL or PyPI name  (default: git+https://github.com/RoboNater/robomate.git)
#   ROBOMATE_REF      git ref to pin        (default: latest)
#   ROBOMATE_CHECKOUT optional checkout dir for scripted runs (skipped if empty)
#   INSTALL_UV        1 to install standalone uv if missing (default: 1)
#   INSTALL_PYTHON    1 to install uv-managed Python if missing (default: 1)
#   PYTHON_VERSION    version for uv python install (default: 3.12)
#   HARNESSES         space-separated list   (default: "claude-code codex opencode antigravity")
#   LOG_FILE          path to write log      (default: /tmp/robomate-setup.log)
#   CORP_MODE         1 to apply corporate SSL cert fixes (default: 0)
#   CORP_CA_BUNDLE    path to corporate CA bundle (default: auto-detect from Git for Windows)

set -euo pipefail

# --- Defaults ----------------------------------------------------------------

ROBOMATE_SOURCE="${ROBOMATE_SOURCE:-git+https://github.com/RoboNater/robomate.git}"
ROBOMATE_REF="${ROBOMATE_REF:-latest}"
ROBOMATE_CHECKOUT="${ROBOMATE_CHECKOUT:-}"
INSTALL_UV="${INSTALL_UV:-1}"
INSTALL_PYTHON="${INSTALL_PYTHON:-1}"
PYTHON_VERSION="${PYTHON_VERSION:-3.12}"
HARNESSES="${HARNESSES:-claude-code codex opencode antigravity}"
LOG_FILE="${LOG_FILE:-/tmp/robomate-setup.log}"
CORP_MODE="${CORP_MODE:-0}"
CORP_CA_BUNDLE="${CORP_CA_BUNDLE:-}"

# --- Helpers -----------------------------------------------------------------

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

log()  { echo -e "${CYAN}[setup]${NC} $*" | tee -a "$LOG_FILE"; }
ok()   { echo -e "${GREEN}[  OK ]${NC} $*" | tee -a "$LOG_FILE"; }
warn() { echo -e "${YELLOW}[WARN ]${NC} $*" | tee -a "$LOG_FILE"; }
fail() { echo -e "${RED}[FAIL ]${NC} $*" | tee -a "$LOG_FILE"; }
die()  { fail "$@"; exit 1; }

separator() { echo "------------------------------------------------------" | tee -a "$LOG_FILE"; }

# Track results for the summary
declare -A RESULTS=()
ERRORS=0

record() {
    local key="$1" status="$2"
    RESULTS["$key"]="$status"
    [[ "$status" == "FAIL"* ]] && ((ERRORS++)) || true
}

# --- Pre-flight --------------------------------------------------------------

: > "$LOG_FILE"
log "robomate setup started at $(date -Iseconds)"
log "Log file: $LOG_FILE"
separator

# Detect environment
log "Detecting environment..."

if [[ -n "${MSYSTEM:-}" ]]; then
    log "  Shell: MSYS2 $MSYSTEM"
else
    log "  Shell: $(basename "${SHELL:-bash}") (not MSYS2)"
fi

PLATFORM="unknown"
case "$(uname -s)" in
    MINGW*|MSYS*) PLATFORM="msys2" ;;
    Linux)        PLATFORM="linux" ;;
    Darwin)       PLATFORM="macos" ;;
    *)            PLATFORM="$(uname -s)" ;;
esac
log "  Platform: $PLATFORM"

# --- Step 1: Check/install uv ------------------------------------------------

separator
log "Step 1: uv"

UV_PATH=""
if command -v uv &>/dev/null; then
    UV_PATH="$(command -v uv)"
    UV_VERSION="$(uv --version 2>&1 || true)"
    log "  Found: $UV_PATH"
    log "  Version: $UV_VERSION"

    # Warn if this is MSYS2 pacman uv (windows-gnu) instead of standalone (windows-msvc)
    if [[ "$UV_VERSION" == *"windows-gnu"* ]]; then
        warn "This is MSYS2's pacman uv (windows-gnu). It cannot manage Python."
        warn "Standalone uv (windows-msvc) is required."
        if [[ "$INSTALL_UV" == "1" ]]; then
            log "  Installing standalone uv to override..."
            UV_PATH=""  # force reinstall
        else
            die "Set INSTALL_UV=1 to install standalone uv, or install it manually."
        fi
    else
        ok "uv is standalone (not pacman)"
        record "uv" "OK: $UV_VERSION"
    fi
fi

if [[ -z "$UV_PATH" ]]; then
    if [[ "$INSTALL_UV" == "1" ]]; then
        log "  Installing standalone uv..."
        # Ensure unzip is available (needed by uv installer)
        if ! command -v unzip &>/dev/null; then
            if [[ "$PLATFORM" == "msys2" ]] && command -v pacman &>/dev/null; then
                log "  Installing unzip via pacman..."
                pacman -S --noconfirm unzip 2>&1 | tee -a "$LOG_FILE"
            else
                die "unzip is required but not found. Install it and retry."
            fi
        fi
        curl -LsSf https://astral.sh/uv/install.sh | sh 2>&1 | tee -a "$LOG_FILE"
        # Source the env so uv is on PATH for the rest of this script
        if [[ -f "$HOME/.local/bin/env" ]]; then
            . "$HOME/.local/bin/env"
        fi
        hash -r
        if command -v uv &>/dev/null; then
            UV_VERSION="$(uv --version 2>&1)"
            ok "uv installed: $UV_VERSION"
            record "uv" "INSTALLED: $UV_VERSION"
        else
            die "uv installation failed — not on PATH after install."
        fi
    else
        die "uv not found. Set INSTALL_UV=1 or install uv manually."
    fi
fi

# --- Step 2: Check/install Python --------------------------------------------

separator
log "Step 2: Python $PYTHON_VERSION"

# Check if uv can find the requested Python version
PY_STATUS="$(uv python find "$PYTHON_VERSION" 2>&1)" && PY_FOUND=1 || PY_FOUND=0

if [[ "$PY_FOUND" == "1" ]]; then
    log "  Found: $PY_STATUS"
    ok "Python $PYTHON_VERSION available"
    record "python" "OK: $PY_STATUS"
else
    if [[ "$INSTALL_PYTHON" == "1" ]]; then
        log "  Installing Python $PYTHON_VERSION via uv..."
        uv python install "$PYTHON_VERSION" 2>&1 | tee -a "$LOG_FILE"
        PY_STATUS="$(uv python find "$PYTHON_VERSION" 2>&1)" && PY_FOUND=1 || PY_FOUND=0
        if [[ "$PY_FOUND" == "1" ]]; then
            ok "Python $PYTHON_VERSION installed: $PY_STATUS"
            record "python" "INSTALLED: $PY_STATUS"
        else
            die "Python $PYTHON_VERSION installation failed."
        fi
    else
        die "Python $PYTHON_VERSION not found. Set INSTALL_PYTHON=1 or install manually."
    fi
fi

# --- Step 3: Corporate SSL certs (optional) -----------------------------------

if [[ "$CORP_MODE" == "1" ]]; then
    separator
    log "Step 3: Corporate SSL certificates"
    # Auto-detect the Git for Windows CA bundle
    if [[ -z "$CORP_CA_BUNDLE" ]]; then
        for candidate in \
            "C:/Program Files/Git/mingw64/ssl/certs/Combined_pem.pem" \
            "/c/Program Files/Git/mingw64/ssl/certs/Combined_pem.pem" \
            "/mingw64/ssl/certs/Combined_pem.pem"; do
            if [[ -f "$candidate" ]]; then
                CORP_CA_BUNDLE="$candidate"
                break
            fi
        done
    fi
    if [[ -z "$CORP_CA_BUNDLE" || ! -f "$CORP_CA_BUNDLE" ]]; then
        warn "Corporate CA bundle not found. Skipping SSL cert setup."
        warn "If you see SSL errors, copy your corporate CA bundle manually."
        record "ssl-certs" "SKIPPED: bundle not found"
    else
        log "  Using CA bundle: $CORP_CA_BUNDLE"
        # MSYS2 ca-bundle.crt
        MSYS2_CA="/usr/ssl/certs/ca-bundle.crt"
        if [[ -f "$MSYS2_CA" ]]; then
            if ! cmp -s "$MSYS2_CA" "$CORP_CA_BUNDLE"; then
                cp "$MSYS2_CA" "${MSYS2_CA}.orig-$(date +%Y%m%d)" 2>/dev/null || true
                cp "$CORP_CA_BUNDLE" "$MSYS2_CA"
                log "  Replaced $MSYS2_CA with corporate bundle"
            else
                log "  $MSYS2_CA already has corporate certs"
            fi
        fi
        # git global config
        git config --global http.sslCAInfo "$CORP_CA_BUNDLE" 2>/dev/null || true
        ok "Corporate SSL certs configured"
        record "ssl-certs" "OK"
    fi
else
    record "ssl-certs" "SKIPPED: not in corp mode"
fi

# --- Step 4: Install robomate tool -------------------------------------------

separator
log "Step 4: Install robomate"

# Resolve latest tag if ROBOMATE_REF is "latest" or empty
if [[ "$ROBOMATE_REF" == "latest" || -z "$ROBOMATE_REF" ]]; then
    if [[ "$ROBOMATE_SOURCE" == git+* ]]; then
        REPO_URL="${ROBOMATE_SOURCE#git+}"
        log "  Resolving latest tag from $REPO_URL..."
        LATEST_TAG=$(git ls-remote --tags --sort=-v:refname "$REPO_URL" 2>/dev/null \
            | sed -n 's#^.*refs/tags/##p' \
            | sed 's/\^{}//' \
            | grep -E '^v?[0-9]+' \
            | head -n 1) || true
        if [[ -n "$LATEST_TAG" ]]; then
            ROBOMATE_REF="$LATEST_TAG"
            log "  Resolved latest tag: $ROBOMATE_REF"
        else
            ROBOMATE_REF="main"
            log "  No version tag found, falling back to: $ROBOMATE_REF"
        fi
    fi
fi

# Build the install spec
if [[ "$ROBOMATE_SOURCE" == git+* ]]; then
    INSTALL_SPEC="${ROBOMATE_SOURCE}@${ROBOMATE_REF}"
else
    INSTALL_SPEC="$ROBOMATE_SOURCE"
fi
log "  Source: $INSTALL_SPEC"

# Check if already installed at the right version
CURRENT_VERSION=""
if command -v robomate &>/dev/null; then
    CURRENT_VERSION="$(robomate --version 2>&1 || true)"
    log "  Currently installed: $CURRENT_VERSION"
fi
log "  Running: uv tool install $INSTALL_SPEC"
if uv tool install "$INSTALL_SPEC" --force 2>&1 | tee -a "$LOG_FILE"; then
    # Refresh PATH for uv tool bin
    UV_TOOL_BIN="$(uv tool dir 2>/dev/null)/../bin" || true
    if [[ -d "$UV_TOOL_BIN" ]]; then
        export PATH="$UV_TOOL_BIN:$PATH"
    fi
    uv tool update-shell 2>&1 | tee -a "$LOG_FILE" || true
    hash -r
    if command -v robomate &>/dev/null; then
        NEW_VERSION="$(robomate --version 2>&1 || true)"
        ok "robomate installed: $NEW_VERSION"
        record "robomate" "INSTALLED: $NEW_VERSION"
    else
        warn "uv tool install succeeded but robomate not on PATH."
        warn "You may need to restart your shell or run: uv tool update-shell"
        record "robomate" "WARN: installed but not on PATH"
    fi
else
    die "uv tool install failed. Check the log at $LOG_FILE"
fi

# --- Step 5: Configure harnesses ---------------------------------------------

separator
log "Step 5: Configure harnesses"
for harness in $HARNESSES; do
    log "  Configuring: $harness"
    # Map harness name to the CLI command to check if it's installed
    case "$harness" in
        claude-code)  cli_cmd="claude" ;;
        codex)        cli_cmd="codex" ;;
        opencode)     cli_cmd="opencode" ;;
        antigravity)  cli_cmd="agy" ;;
        *)            cli_cmd="$harness" ;;
    esac
    if ! command -v "$cli_cmd" &>/dev/null; then
        warn "  $harness: CLI '$cli_cmd' not found on PATH — skipping"
        record "harness:$harness" "SKIPPED: $cli_cmd not on PATH"
        continue
    fi
    harness_version="$("$cli_cmd" --version 2>&1 || echo "unknown")"
    log "  $harness version: $harness_version"
    if robomate install "$harness" 2>&1 | tee -a "$LOG_FILE"; then
        ok "  $harness configured"
        record "harness:$harness" "OK: $harness_version"
    else
        fail "  $harness configuration failed"
        record "harness:$harness" "FAIL: see log"
    fi
done

# --- Step 6: Verify ----------------------------------------------------------

separator
log "Step 6: Verify installation"
if robomate install --list 2>&1 | tee -a "$LOG_FILE"; then
    ok "Verification passed"
    record "verify" "OK"
else
    warn "Verification reported issues — check output above"
    record "verify" "WARN: see output"
fi

# --- Step 7: Optional checkout for scripted runs ------------------------------

if [[ -n "$ROBOMATE_CHECKOUT" ]]; then
    separator
    log "Step 7: Clone checkout for scripted runs"
    log "  Target: $ROBOMATE_CHECKOUT"
    if [[ -d "$ROBOMATE_CHECKOUT/.git" ]]; then
        log "  Checkout already exists — updating..."
        (cd "$ROBOMATE_CHECKOUT" && git fetch origin && git checkout "$ROBOMATE_REF") 2>&1 | tee -a "$LOG_FILE"
    else
        CLONE_URL="${ROBOMATE_SOURCE#git+}"
        log "  Cloning from $CLONE_URL ..."
        git clone "$CLONE_URL" "$ROBOMATE_CHECKOUT" 2>&1 | tee -a "$LOG_FILE"
        (cd "$ROBOMATE_CHECKOUT" && git checkout "$ROBOMATE_REF") 2>&1 | tee -a "$LOG_FILE"
    fi
    log "  Syncing checkout environment..."
    (cd "$ROBOMATE_CHECKOUT" && uv sync --locked --all-packages --compile-bytecode) 2>&1 | tee -a "$LOG_FILE"
    if [[ -f "$ROBOMATE_CHECKOUT/pyproject.toml" ]]; then
        ok "Checkout ready at $ROBOMATE_CHECKOUT"
        record "checkout" "OK: $ROBOMATE_CHECKOUT"
    else
        fail "Checkout does not look like a robomate repo"
        record "checkout" "FAIL: missing pyproject.toml"
    fi
else
    record "checkout" "SKIPPED: not requested"
fi

# --- Summary ------------------------------------------------------------------

separator
separator
log "SUMMARY"
separator
for key in uv python ssl-certs robomate verify checkout; do
    printf "  %-20s %s\n" "$key:" "${RESULTS[$key]:-n/a}" | tee -a "$LOG_FILE"
done
for harness in $HARNESSES; do
    key="harness:$harness"
    printf "  %-20s %s\n" "$harness:" "${RESULTS[$key]:-n/a}" | tee -a "$LOG_FILE"
done
separator
if [[ "$ERRORS" -gt 0 ]]; then
    fail "$ERRORS error(s). Review the log at $LOG_FILE"
    exit 1
else
    ok "Setup complete — no errors"
    exit 0
fi
