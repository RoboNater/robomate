#!/usr/bin/env bash
# Run from an MSYS2 UCRT64 login shell with MSYS2_PATH_TYPE=inherit.
# ROBOMATE_REF is the full commit SHA. ROBOMATE_CHECKOUT and LOG_FILE are paths.
# Set HARNESSES to an empty string to skip configuration. INSTALL_UV=0 and
# INSTALL_PYTHON=0 disable bootstrapping. CORP_MODE=1 uses system trust for uv.

set -euo pipefail

readonly repository=https://github.com/RoboNater/robomate
readonly raw=https://raw.githubusercontent.com/RoboNater/robomate
# Keep in step with the tested minimum in pyproject.toml and install-tool.py.
readonly bootstrap_uv_version=0.12.18
readonly python_version=3.12

die() { printf 'Setup failed: %s\n' "$*" >&2; exit 1; }

shell_path() {
    if command -v cygpath >/dev/null; then
        cygpath -u -- "$1"
    else
        printf '%s\n' "$1"
    fi
}

native_path() {
    if command -v cygpath >/dev/null; then
        cygpath -w -- "$1"
    else
        printf '%s\n' "$1"
    fi
}

uv_supported() {
    local version
    version=$("$1" --version) || return 1
    [[ "$version" != *windows-gnu* && "$version" =~ ^uv\ ([0-9]+)\.([0-9]+)\.([0-9]+) ]] ||
        return 1
    local major=${BASH_REMATCH[1]} minor=${BASH_REMATCH[2]} patch=${BASH_REMATCH[3]}
    local min_major min_minor min_patch
    IFS=. read -r min_major min_minor min_patch <<< "$bootstrap_uv_version"
    (( major > min_major ||
       (major == min_major && (minor > min_minor || (minor == min_minor && patch >= min_patch))) ))
}

bootstrap_uv() (
    local destination=$1 script
    script=$(mktemp)
    trap 'rm -f -- "$script"' EXIT
    if ! curl --proto '=https' --proto-redir '=https' -fsSL \
        "https://astral.sh/uv/$bootstrap_uv_version/install.sh" -o "$script" ||
       ! UV_INSTALL_DIR="$destination" UV_NO_MODIFY_PATH=1 sh "$script"; then
        die 'Could not bootstrap uv. If your proxy requires Windows certificate trust, install standalone uv first.'
    fi
)

setup() {
    local ref=${ROBOMATE_REF:-} checkout=
    [[ "$ref" =~ ^[0-9a-f]{40}$ ]] || die 'ROBOMATE_REF must be a full, lowercase commit SHA.'
    if [[ -n "${ROBOMATE_CHECKOUT:-}" ]]; then
        checkout=$(shell_path "$ROBOMATE_CHECKOUT")
        [[ "$checkout" == /* ]] || die 'Choose an absolute path for the optional checkout.'
    fi

    # MSYS2 login may set HOME to /home/<user>. Native Git looks at HOME first.
    if [[ -n "${USERPROFILE:-}" ]]; then
        HOME=$(shell_path "$USERPROFILE")
        export HOME
    fi
    git --version || die 'Git is required. Install Git for Windows and add it to PATH.'

    if [[ "${CORP_MODE:-0}" == 1 ]]; then
        export UV_SYSTEM_CERTS=true
        printf '%s\n' 'uv will use system certificate trust. Git uses its existing trust configuration.'
    fi

    local uv_bin="$HOME/.local/bin" uv
    export PATH="$uv_bin:$PATH"
    uv=$(type -P uv || true)
    if [[ -z "$uv" ]] || ! uv_supported "$uv"; then
        [[ "${INSTALL_UV:-1}" == 1 ]] ||
            die "Install standalone uv $bootstrap_uv_version or later and add it to PATH."
        command -v curl >/dev/null || die 'curl is required to install standalone uv.'
        if command -v cygpath >/dev/null; then
            command -v unzip >/dev/null || die 'Install unzip in MSYS2 and run setup again.'
        fi
        bootstrap_uv "$uv_bin"
        hash -r
        uv=$(type -P uv) || die 'Standalone uv was not found after installation.'
        uv_supported "$uv" || die 'The installed uv is unusable. Check which uv is on PATH.'
    fi
    export UV
    UV=$(native_path "$uv")
    "$uv" --version

    local python_path
    if ! python_path=$("$uv" python find --no-project "$python_version"); then
        [[ "${INSTALL_PYTHON:-1}" == 1 ]] ||
            die "Install Python $python_version or enable uv-managed Python downloads."
        "$uv" python install "$python_version"
        python_path=$("$uv" python find --no-project "$python_version")
    fi
    export UV_PYTHON="$python_path"

    # The supported installer handles the locked pins, staging and verification.
    if ! "$uv" run --no-project --python "$UV_PYTHON" \
        "$raw/$ref/scripts/install-tool.py" --ref "$ref"; then
        die "The pinned robomate install failed. See the installer's diagnostic above."
    fi

    local tool_bin
    tool_bin=$("$uv" tool dir --bin)
    tool_bin=$(shell_path "$tool_bin")
    "$uv" tool update-shell
    export PATH="$tool_bin:$PATH"
    "$tool_bin/robomate" --help >/dev/null

    local harness command_name status=0
    local -a harnesses
    read -r -a harnesses <<< "${HARNESSES-claude-code codex opencode antigravity}"
    for harness in "${harnesses[@]}"; do
        case "$harness" in
            claude-code) command_name=claude ;;
            antigravity) command_name=agy ;;
            *) command_name=$harness ;;
        esac
        if command -v "$command_name" >/dev/null ||
           command -v "$command_name.cmd" >/dev/null ||
           command -v "$command_name.bat" >/dev/null; then
            "$tool_bin/robomate" install "$harness" || status=1
        else
            printf 'Skipping %s: %s was not found on PATH.\n' "$harness" "$command_name"
        fi
    done
    if (( ${#harnesses[@]} )); then
        # The audit also reports missing entries for CLIs setup did not configure.
        "$tool_bin/robomate" install --list ||
            printf '%s\n' 'Review the harness audit above for missing or stale entries.'
    fi
    (( status == 0 )) || die 'Harness configuration failed. See the diagnostics above.'

    if [[ -n "$checkout" ]]; then
        printf 'Cloning %s at %s into %s\n' "$repository" "$ref" "$checkout"
        git clone --no-checkout -- "$repository" "$checkout"
        git -C "$checkout" fetch --no-tags origin "$ref"
        git -C "$checkout" checkout --detach "$ref"
        (cd -- "$checkout" && "$uv" sync --locked --all-packages --compile-bytecode)
    fi

    printf 'Setup completed for robomate %s.\n' "$ref"
}

log_file=$(shell_path "${LOG_FILE:-${TMPDIR:-/tmp}/robomate-setup.log}")
printf 'Writing setup output to %s\n' "$log_file"
setup 2>&1 | tee -- "$log_file"
