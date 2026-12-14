# Environment inheritance across robomate processes

For [#726](https://github.com/RoboNater/robomate/issues/726), adopt a hybrid
policy. At robomate's process boundaries, require explicit forwarding of
robomate state and harness configuration. Preserve the host environment used
by operator tools and authenticated harnesses. Use a cleared platform base
where the child has a narrow contract, such as an isolated smoke run or
fixture-owned subprocess. Keep the existing hub binding and sandbox checks.

This inventory describes `ae39879`. It covers maintained Python and shell
entry points. The frozen `scripts/poc/` and archived experiments were searched
to identify historical references. The child requirements below are based on
repository readers, tests and published tool behavior. The complete set of
variables required by external credential helpers, wrappers or provider
plugins depends on the operator's installation.

## Child requirements

| Group | What the child uses |
| --- | --- |
| Executables and shell | Keep `PATH` for harness wrappers, Python, uv, git and forge clients. On Windows preserve `SystemRoot`, `ComSpec` and `PATHEXT` where shell commands and shims are used. Resolve Windows shims before spawning. Keep `MSYSTEM` where Git Bash needs it. Normalize environment-key comparisons case-insensitively on Windows. On POSIX retain the case of host variables, including lowercase proxy names. [Python subprocess documentation](https://docs.python.org/3.12/library/subprocess.html#subprocess.Popen) |
| Profile and temporary files | `HOME` on POSIX and `USERPROFILE` on Windows locate user files. Some POSIX tools running on Windows also use `HOME`. XDG config/data/cache/state roots or `APPDATA` and `LOCALAPPDATA` locate settings, authentication, caches and state. Keep `TMPDIR`, `TEMP` and `TMP` as appropriate, or set them to the lane's writable temporary directory. Rewrite `PWD` to match the child's real working directory on launcher paths. |
| Encoding and terminal | Preserve locale settings (`LANG`, `LC_*`) and explicit Python encoding settings such as `PYTHONUTF8` and `PYTHONIOENCODING` where used. Interactive children also need terminal settings such as `TERM`. A redirected stream's encoding is a separate subprocess setting. |
| Network and trust | Preserve configured `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` and their client-supported lowercase spellings for networked children. The loopback hub needs the applicable proxy bypass. Preserve client-specific trust settings such as `SSL_CERT_FILE` and `SSL_CERT_DIR` for HTTPX and uv, `UV_SYSTEM_CERTS` for uv, `GIT_SSL_CAINFO` for git, and `NODE_EXTRA_CA_CERTS` where a Node client uses it. Each client reads its own subset. [uv environment reference](https://docs.astral.sh/uv/configuration/environment/) |
| uv and test tools | `UV_CACHE_DIR` can select a writable or prepopulated cache. Index and Python selection may depend on operator uv settings. Child worktree launches remove the launcher's venv and uv recursion state. Preserve `PYTEST_XDIST_AUTO_NUM_WORKERS` as the lane's test budget except when an explicit zero clears it. |
| Forge and git | Git, `gh` and `glab` use their own config, credential and keychain helpers, environment tokens and host selection. Preserve operator inputs such as `GH_CONFIG_DIR`, `GH_TOKEN`/`GITHUB_TOKEN`, `GITLAB_TOKEN`, git config roots and `SSH_AUTH_SOCK` where the selected tool uses them. Hub GitLab API settings are a separate hub-owned contract. Checkout routing variables such as `GIT_DIR` need independent treatment at an isolated checkout boundary. |

### Harness configuration and authentication

These inputs belong to an authenticated harness or its operator preflight.
A local test child can use synthetic profile paths and fake credential
sources. An MCP bridge needs hub selection and authentication, plus its
runtime and transport settings.

| Harness | Inputs to preserve at an operator launch |
| --- | --- |
| Claude Code | `CLAUDE_CONFIG_DIR` (or the normal user profile), project settings and the account login, or provider input such as `ANTHROPIC_API_KEY` when configured. Account login can depend on the OS credential store. `CLAUDECODE` marks a parent session and needs a separate boundary rule, as in the existing post-run path. |
| Codex | `CODEX_HOME` or the default user profile for config, sessions and stored login. Preserve the configured credential-store access and provider-specific API inputs (for example `OPENAI_API_KEY` on an API-key route). Codex's own MCP environment forwarding is a distinct contract. |
| OpenCode | User/project config, explicitly selected `OPENCODE_CONFIG` or `OPENCODE_CONFIG_DIR`, the auth data root (`XDG_DATA_HOME`/platform default) and provider credentials. Inline launch config needs the version/provenance rule below. See the [repository's OpenCode auth observations](idle-waits-investigation.md). |
| Antigravity | User profile and `.gemini` config, login state and any operator runtime settings required by `agy`. The doctor path explicitly sets `AGY_HOME`, `HOME` and `USERPROFILE` to its profile. The earlier prepared-run design redirected home and retained git and XDG pointers. Treat those historical producers separately from current consumers. See the [Antigravity investigation](../harness-investigation-opencode-antigravity.md). |
| Devin | Workspace/user MCP config, platform credential storage and operator network settings. The observed Windows CLI uses roaming app data and Linux can use XDG roots. See the [Devin investigation](../harness-investigation-devin-cli.md). |

API keys, OAuth sessions, OS credential stores and provider-configured
variable names are alternative authentication paths. A static list of example
key names would miss some supported installations. Keep credentials out of
inventory values, generated docs and validation output.

## Boundary inventory

The search included mappings named `env` or `environ`, subprocess calls with
and without `env=`, MCP stdio and Windows job wrappers, shell exports and
the JavaScript permission plugin. To refresh it from the repository root:

```sh
rg -n 'os\.environ|\bgetenv\(|\benv\s*=|\benviron\s*[:=]|process\.env' scripts internal packages dev tests
rg -n 'subprocess\.|create_subprocess|open_process\(|stdio_client\(|Start-Process|\$env:|\b(export|unset)\b' scripts internal packages dev
```

| Boundary and current mechanism | What the receiver needs |
| --- | --- |
| **Agent lane → test suite.** `tests/conftest.py` strips `LAUNCHER_ENV` and `ROBOMATE_TOKEN*`, replaces XDG/Windows state and config directories, and isolates cwd. `LAUNCHER_KEPT` and the producer check cover the collected builders. | Tests need executables, encoding, writable temp and uv cache, and the configured xdist budget. Hub selection, launch identity, telemetry and harness config should come from the test. Tests that exercise a real user tool need a deliberately specified profile. |
| **Launcher → live harness, including start, resume and workspace setup.** `scripts/agent-launcher.py` clears hub selection, run-log, permission and launch variables in `cleared_environment()`, and `child_environment()` adds selected inputs. The workspace setup command receives the constructed environment. `internal/launcher_common.py:launch_environment()` rewrites `PWD`, adjusts `PATH` and clears the launcher's `VIRTUAL_ENV` and `UV_RUN_RECURSION_DEPTH`. | The harness needs its login/config, normal worktree tools, network, writable temp/cache and current identity. Generate selection and telemetry for this lane. A remote bridge needs the selected URL and token-file path. A local bridge uses its workspace binding and selected hub ID. A setup command needs worktree tooling and may need forge/network access. Its required robomate inputs should be checked separately before shrinking its environment. |
| **Start-run → hub, operator CLI, launcher and post-run entry point.** `operator_environment()` removes `ROBOMATE_HUB_URL` and `ROBOMATE_TOKEN*` and applies `launch_environment()`. `start_agents()` adds the lane log pointer. Repository clone and forge/preflight calls also spawn tools. | A hub needs its checkout and intentional server settings, operator registry/config, git/forge auth and network. The launcher can additionally need harness profiles and login. The lane log pointer belongs to its selected launcher. Treat `ROBOMATE_HUB_ID` and other ambient selectors as distinct from intentional server settings when separating these child contracts. |
| **OpenCode config probes and overlays.** `internal/opencode_headless.py:prepare()` passes a copied environment to version and config probes, merges inherited `OPENCODE_CONFIG_CONTENT`, then builds version-specific policy. `opencode_environment()` and the doctor and post-run paths also produce inline config. The v1 permission plugin reads the per-launch trace path and launch ID. | Probes and the final child need a consistent config view for the chosen binary. The launcher derives permissions and per-launch config. The permission plugin needs only the trace inputs it uses. Normal auth/profile access still applies. |
| **Harness → bridge, modeled by mock Codex.** `dev/fakes/mock-harness.py:bridge_environment()` strips `ROBOMATE_*` and `HUB_*` for Codex and restores names supplied by `-c` overrides. In `scripts/agent-launcher.py`, `hub_flags()` and `Identity.bridge_flags()` supply selection and identity. | The bridge needs its executable and stdio, selected hub binding/credentials, identity, optional telemetry, and transport settings. Preserve the test's independent check that a missing forward does not accidentally work through ambient inheritance. The fake models robomate namespace forwarding. Check the external harness for its wider environment rules. |
| **Isolated smoke run.** [The smoke recipes](smoke-hub.md) and [worker guide](../../guides/worker.md) list variables to clear and paths to replace. | Keep OS/tool essentials and approved network/cache inputs. Supply a temporary checkout, own port, state, operator token-file path, and temporary XDG or Windows app-data roots. The normal forge login may be hidden by those roots. Use the documented isolated routes for credential-free smoke checks. |
| **Doctor, ask and post-run → harness.** `scripts/agent-launcher.py` configures their distinct isolation. OpenCode doctor clears `OPENCODE_*`, sets profile roots and builds its own overlay. Post-run strips owned namespaces, `CLAUDECODE` and inline OpenCode content, and applies harness-specific rules. | Doctor and post-run need only their intended profile/login, reviewed artifact or workspace paths, and external tooling permitted by their separate policy. Ask turns off the robomate MCP entry on supported harnesses. A shared environment function must preserve each path's no-hub behavior and independent config verification. |
| **MCP install/preflight → executable probes and bridge.** `mcp_discovery.py` resolves operator config and probes PATH. `mcp_probe.py:_probe()` filters hub/robomate variables, `AGENT_NAME` and inline OpenCode config, then adds a probe flag. `install_probe.py` runs executable identity detection. | Install discovery intentionally sees selected harness config. The stdio probe needs the declared executable, runtime/platform environment and probe flag for tool discovery. It needs no worker identity or run credential. |
| **CLI/common/hub → git and forge tools.** Repository discovery, worktrees, branch operations, cleanup and registry checks commonly inherit. Forge preflight and merge gates add tool-specific output or prompt settings. `certify.py` and `certify_probe.py` clear git context for specific subprocesses and supply isolated overrides. | Git/forge operations need the target checkout, executable lookup, operator auth and network. Certification needs the temporary checkout and deliberate git settings. Keep those modes distinct. |
| **Installer and helper → uv/tools.** `scripts/install-tool.py:uv_environment()` clears constraint/override inputs and adds explicit install overrides. `internal/run_common.py:run()` overlays supplied keys on the parent environment. Other status/version and host diagnostics mostly inherit process context. | Installer children need tool/bin/cache and Python settings, platform paths, network trust and index auth. Preserve the existing install policy on constraints. Treat helper overlays as caller-supplied additions, and keep diagnostics on the same configuration as the operation they diagnose. |
| **Developer utilities and fakes → test children.** `dev/fakes/`, `dev/operator-channel-driver.py`, `dev/measure-call-bytes.py`, and `dev/rbm-bench/` use inherited, synthetic or intentionally isolated environments. | They need fixture-specific MCP addresses, timeouts and stub commands, plus platform essentials. The benchmark jail and service processes have their own isolation contract. Reuse base-building code only where the behavior matches. |

Some search hits are readers rather than process launchers. For example,
`HubSettings.from_env()`, bridge discovery/config and registry helpers consume
an environment or mapping. `robomate up` supplies its settings overlay in
process. These readers define which runtime values a child needs even where
its parent uses implicit inheritance. Leave standalone operator settings
supported when narrowing inheritance at a managed boundary.

## Keep-list review and the OpenCode decision

The current keep-list includes values emitted by older prepared-run code.
A reason based on absent literal readers misses dynamic lookups, Python
libraries and children such as git. The current reader check includes
`scripts/`, `internal/`, `packages/`, and the harness plugin.

| Current keep-list name | Reader and proposed test treatment |
| --- | --- |
| `PYTHONUTF8`, `UV_CACHE_DIR`, `PYTEST_XDIST_AUTO_NUM_WORKERS` | Python startup, uv/launcher cache resolution, and pytest-xdist respectively. Retain the host/tool settings and test the explicit lane overrides. |
| `PWD`, `TEMP`, `TMP`, `TMPDIR` | Worktree tools and temp APIs. Keep a writable harness temp location, set child `PWD` from cwd, and assert against the fixture path where it matters. |
| `HOME`, `USERPROFILE` | `Path.home()` and external tools consume them. Keep host roots for ordinary operator tools. Set both to a fixture home where tests read user config. |
| `CODEX_HOME` | Codex session lookup in `scripts/agent-launcher.py` and config lookup in `packages/cli/src/robomate/mcp_discovery.py`. Isolate it for application tests. An authenticated Codex launch can keep the intended profile. |
| `OPENCODE_CONFIG` | The former `scripts/check-mcp-tools.py:json_config_paths()` was the reader in the [November 28 report](https://github.com/RoboNater/robomate/issues/726#issuecomment-7232713158). [#823](https://github.com/RoboNater/robomate/pull/823) removed that script and test. Current `mcp_discovery.py` still reads the path. Install/uninstall fixtures clear it locally. Make that test isolation shared and keep the explicit operator input in config discovery. |
| `ROBOMATE_PERMISSION_STATUS_DIR`, `ROBOMATE_PERMISSION_EVENTS`, `ROBOMATE_PERMISSION_LAUNCH` | The launcher and `opencode_headless.py` handle launch-local status and trace paths. `internal/permission-events.mjs` directly reads the latter two. Drop ambient values in isolated tests and generate paths and IDs for the exact launch that needs them. |
| `GIT_CONFIG_GLOBAL`, `XDG_CACHE_HOME`, `XDG_DATA_HOME` | Prepared-run Antigravity reasons refer to earlier producers. Git consumes its config pointer and external tools consume XDG roots. Keep them for normal host tools and redirect or clear them for fixtures that need isolated git config, caches or auth data. |

For a managed OpenCode start or resume, build `OPENCODE_CONFIG_CONTENT`
fresh for the detected major version. This applies to v1 as well as v2.
Sanitize the input to configuration and permission probes before they resolve
effective settings, so the final child sees policy based on the same config.
Normal `OPENCODE_CONFIG` file selection is deliberate operator configuration
on an ordinary launch and remains supported. Treat that path and
`OPENCODE_CONFIG_DIR` as profile inputs when choosing an isolated profile.
Resolve a deliberately supplied config file in its documented context.
OpenCode v2 translates supported v1 file settings, but v1 plugin
implementations require porting. Filtering a few legacy inline keys would
still leave the caller's launch-specific state in the new child. [OpenCode v2 migration guide](https://opencode.ai/docs/migrate-v1)

If operators need an inline override for managed launches, take it from an
explicit robomate launch input with a documented schema and precedence.
Validate it against the chosen major version and apply launcher-owned
settings deterministically. First check for any existing callers relying on
implicit inline inheritance. The historical regression is a test-isolation
failure and the merge is visible in code. A production v1-to-v2 failure has
yet to be established.

## Options

| Option | Windows | Harness auth, proxies and trust | New variable |
| --- | --- | --- | --- |
| **A. One module for boundary-specific blocklists** | Low migration risk since inherited OS settings survive. Needs a common Windows key-matching rule. | Existing profiles, API keys, OAuth/keychain pointers and operator network settings keep working. Ambient config still passes by default. | Producer checks catch known builders. A variable exported by a new wrapper or read by a new harness can cross until someone adds a rule. |
| **B. Clear everything and allowlist each child** | Every boundary has to account for system variables, cmd/npm shims, path lookup, app data and temp behavior. Validate natively on Windows. | Every provider credential input, credential helper, proxy and CA path needs an explicit entry or extension point. Credible for bounded local children with controlled fixtures. High compatibility risk for general operator launches. | An unclassified name is absent by construction. Each addition needs a boundary contract and test. |
| **C. Explicit owned/config inputs, host pass-through** | Inherits platform base for live operator children. Normalize matching and test path/shim resolution and isolated mappings. | Config and login pointers get a decision per harness and mode. Preserve provider authentication and normal proxies/trust for real tools. Clear or replace test profile pointers. | New `ROBOMATE_*`, `HUB_*`, `AGENT_*` and config names within classified harness config families are denied by default at boundaries using the policy. New external config families merit reader/producer review. Unknown host variables still pass through on compatibility boundaries. |

Choose C for authenticated/operator launches and B for tightly specified
isolated children. Option A is a behavior-preserving extraction step.

## One checked inventory

Use a pure common environment policy that takes an input mapping, boundary
and explicit overrides. Put it in `packages/common/` so new production
callers and the test fixture can import the same decisions. Keep metadata
small: variable name or family, consumers and allowed source per boundary
(ambient, explicit, generated, or absent). Keep detection of an authorized
hub, file reads and subprocess launch in the callers. For a fixture, apply
the shared policy using monkeypatch and then set test-owned paths. A test can
add its deliberate overrides afterwards.

One inventory removes duplicate lists. Independent checks are still needed
to detect omissions. Discover producer sites across maintained scripts,
internal modules and packages. Exercise launch modes and harness variants
with stubbed children and collect actual emitted names. Include forwarding
on argv and the plugin's trace inputs. Check reader sites for kept config
pointers, including dynamic lookups and external tool readers documented in
the inventory. Flag new unclassified owned variables and config producers
with their source location. A literal-key scan is useful evidence alongside
behavioral tests and review.

Assert the environments of fake children with synthetic values. Cover
inherited identity disappearing, a fresh target being forwarded, deliberate
test overrides working, and use of platform, encoding, proxy, CA, uv-cache
and auth-profile inputs on their respective boundaries. Test mixed-case
names, shims, non-ASCII paths and app-data/temp behavior on native Windows
as well as POSIX. For OpenCode, check v1 and v2 probes and child config with
the same sanitized inputs and an explicit selected config file. Check
`OPENCODE_CONFIG` isolation on the current discovery path and keep coverage for
deliberate operator config selection.

Replace smoke unset lists with a runner that constructs an isolated child
environment from the same policy. Prefer running the command directly to
printing shell exports that a user would have to evaluate. The wrapper
should work from both POSIX and PowerShell, use the same temporary
state/config and checkout for start and stop, and preserve the documented
cleanup sequence. Keep the isolation contract in the guide. Until a runner
is available, generate the shell-specific unset fragments from policy and
check the generated output in CI.

## Migration and follow-ups

1. Add current-reader fixture coverage and classify `OPENCODE_CONFIG`,
   `CODEX_HOME` and the related profile selectors. Retire the
   [#4 nit about the deleted audit test](https://github.com/RoboNater/robomate/issues/4#issuecomment-7257545449)
   by covering today's discovery path. Reuse the existing install/uninstall
   fixture behavior. This advances the fixture fix from [#725](https://github.com/RoboNater/robomate/issues/725).
2. Extract existing rules to common policy with parity tests. Expand
   discovery of producers and readers. Replace the duplicate classifier and
   keep-list machinery from [#492](https://github.com/RoboNater/robomate/issues/492),
   [#531](https://github.com/RoboNater/robomate/issues/531) and
   [#592](https://github.com/RoboNater/robomate/issues/592) when the replacement
   covers the same behavior. Wire the test fixture, then the isolated smoke
   runner and probe. The runner supersedes the hand-maintained unset mechanism
   from [#541](https://github.com/RoboNater/robomate/issues/541).
3. Change the OpenCode managed-launch contract separately. Check existing
   usage and validate both major versions, start/resume, discovery and the
   no-hub modes before changing precedence for inherited inline overlays.
4. Adopt owned-namespace filtering at live launcher boundaries one path at
   a time. Start with the more constrained subprocesses and keep the
   operator-to-hub and operator-to-harness contracts distinct. Validate
   installed harness login, Git Bash/native Windows, an operator proxy and
   custom CA, and normal local/remote bridge binding on the supported hosts.
   Preserve [#511](https://github.com/RoboNater/robomate/issues/511)'s binding
   and fail-closed discovery behavior and keep its independent mock check.

Each proposed step can land independently with its own acceptance checks.
[#921](https://github.com/RoboNater/robomate/issues/921) tracks the decision
on whether to adopt the rollout.
