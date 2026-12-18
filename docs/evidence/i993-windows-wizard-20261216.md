# Windows installer desktop validation for #993

See the [v0.3.0-rc.1 release candidate record](i993-release-candidate-20261217.md)
for the published installer, checksum, and clean install and upgrade checks.

The runs used VirtualBox 7.2.6 and Windows Server 2025 Standard Evaluation
with Desktop Experience, build `10.0.26100.32230`, on
`robomate-i993-server2025-clean`. The wizard ran in the interactive desktop
session of standard user `RBM993\Robomate993`. The `clean-prerequisites`
snapshot (`46322712-aba4-4d72-b360-641cd69040f8`) supplied MSYS2 and Git for
Windows `2.56.1.windows.2`, with an empty uv and robomate baseline.

| Build | Installer SHA-256 | Manual run |
| --- | --- | --- |
| `e8dc4c8036eb48efb7634ac2609846d6091aaf44` | `c44e627aaee5630f0937b01a688e293215f894cccfce5dcc5f8bd123b1b24134` | [49724075917](https://github.com/RoboNater/robomate/actions/runs/49724075917) |
| `c6a434b19d26aaf581eafa628ea5d6de5e52180d` | `c668935bf561c197a9eba9142e0c53cec772b947bbbe011430fc21e5548bd116` | [49806470476](https://github.com/RoboNater/robomate/actions/runs/49806470476) |

Raw evidence paths below are relative to the local preparation folder's
`guest-output/bob/`. `setup.log` comes from the standard user's
`%LOCALAPPDATA%\robomate\setup.log`.

| Check | Build, snapshot and uv | Wizard result and evidence |
| --- | --- | --- |
| 1. Clean install | `e8dc4c8` on `clean-prerequisites`; `c6a434b` on `bob-real-harness-prerequisites`; uv absent to `0.12.18` in both | Both interactive runs passed through Welcome, License, Environment Detection, Installation Options, Installing and Finish. `01-clean-retry/01-welcome.png` through `08-finish.png` and `setup.log`; `08-harnesses/fresh-baseline.txt`, `01-welcome.png` through `06-result.png` and `setup.log`. |
| 2. Installed content | `e8dc4c8`, `clean-prerequisites` after check 1, uv `0.12.18` | Independent verifier reported version `0.2.0`, exact commit `e8dc4c8036eb48efb7634ac2609846d6091aaf44`, runtime pins match and pywin32 absent. `01-clean-retry/verify-installed.txt` and `setup.log`. |
| 3. New terminal | `e8dc4c8` on `clean-prerequisites` and `c6a434b` on `bob-real-harness-prerequisites`, each after Finish, uv `0.12.18` | In PowerShell opened from the desktop, `robomate --help` and `robomate install --list` both exited 0. The rebuilt install reported Claude Code, Codex, OpenCode and Antigravity current in user scope. Devin and Cline were absent from the guest. `01-clean-retry/new-terminal.txt` and `setup.log`; `08-harnesses/07-new-terminal.png`, `new-terminal-list.txt`, `new-terminal-help.txt` and `setup.log`. |
| 4. Existing installs | `c6a434b`, independent restores of `bob-clean-installed`, uv `0.12.18` | Both upgrades passed. The supported install at `e8dc4c8` reached Finish and opened its log. The second branch replaced the supported install with a bare `uv tool install` of robomate `0.1.0` at `e9b3934bec2017e869aa7279dbd077c20408a121`, including pywin32. The wizard upgraded it in place and reached Finish. Both verifiers confirmed the rebuilt pin, locked runtime versions and pywin32 exclusion. `04-supported/01-welcome.png` through `07-open-log.png`, `setup.log` and `verify-installed.txt`; `04-bare/baseline.txt`, `01-welcome.png` through `06-result.png`, `setup.log` and `verify-installed.txt`. |
| 5. Running MCP | `c6a434b`, `bob-clean-installed`, uv `0.12.18` | Passed. With desktop MCP PID 4352 held open, the wizard displayed Installation Aborted and reported step 5 had not begun. The log named the launcher, its starter and the owning Python process and gave stop commands. A cold boot of the same guest disk after a VirtualBox heartbeat timeout stopped MCP. The older `e8dc4c8` pin and `--help` survived. The wizard retry reached Finish and logged `c6a434b`. `05-held-mcp-retry/before.txt`, `mcp-process.csv`, `06-refusal.png`, `setup-refusal.log`, `after-refusal.txt`, `retry/06-result.png` and `retry/setup.log`. |
| 6. Failures | `e8dc4c8` and `c6a434b` offline, `c6a434b` without MSYS2 or Git. Independent restores of `clean-prerequisites`, uv absent. | Both offline runs reached Installation Aborted and logged curl's DNS failure. The rebuild displayed the cause without opening details. `06-network/06-error.png` and `setup.log`, `06-network-rebuilt/06-error.png` and `setup.log`. Missing MSYS2 stopped at Environment Detection with an installation prompt before `setup.log` existed. `06-msys2/03-environment.png`, `04-msys2-block.png` and `no-setup-log.txt`. Missing Git reached Installation Aborted and automatically displayed the Git prerequisite diagnostic. `06-git/prerequisite.txt`, `05-installing.png` and `setup.log`. |
| 7. Options | `c6a434b`, independent restore of `bob-clean-installed`, uv `0.12.18` | Selected both options and reached Finish. The checkout at `C:\Users\Robomate993\robomate i993 checkout` was detached at the full build SHA and had a synced `.venv`. The log recorded Windows certificate trust for uv, and the user-level `UV_SYSTEM_CERTS` value was empty after setup. `07-options/direct/04-options-selected.png`, `06-result.png`, `setup.log` and `checkout.txt`. Private-CA verification is tracked in [#1019](https://github.com/RoboNater/robomate/issues/1019). |
| 8. Interactive follow-ups from #996 | Both builds on the clean and restored branches above | The environment page found `C:\msys64`. Both builds bootstrapped uv and reached Finish, the Open setup log checkbox opened Notepad, and the rebuilt wizard showed failure diagnostics by default. `01-clean-retry/03-environment.png`, `06-details.png`, `08-finish.png` and `09-open-log.png`; `04-supported/07-open-log.png`; `06-git/05-installing.png`. The rebuilt wizard detected and configured real Claude Code, Codex, OpenCode and Antigravity, and its built-in audit and the fresh-terminal audit reported all four current. `08-harnesses/harness-versions.txt`, `03-environment.png`, `06-result.png`, `setup.log` and `new-terminal-list.txt`. Corporate trust with ordinary HTTPS endpoints passed as described in check 7. Private-CA verification is tracked in [#1019](https://github.com/RoboNater/robomate/issues/1019). |

The initial headless attempt reached Installing and then the entire guest
stopped responding. VirtualBox recorded a heartbeat timeout, and pause/resume
and ACPI shutdown did not recover it. The case was powered off after saving
the screenshots and guest-health excerpt in `01-clean/`. No setup log was
retrieved from this attempt. Restoring the clean snapshot and starting with
the VirtualBox GUI frontend produced the successful clean run. The offline
case also recorded a separate guest bugcheck during shutdown, after its
wizard result and log had been collected, in `06-network/vbox-guest-health.txt`.

`bob-clean-installed` (`79314460-d3cb-4ad1-9734-f85e1cf3a297`) was taken
after the successful clean run, after normal shutdown. It is the independent
starting point for cases that need a supported install.

The check 5 attempt recorded Defender events 1116 and 1117 for
`Behavior:Win32/SuspClickFix.G2`, with the affected guest processes under the
uv-managed Python and installed robomate Python paths. Defender reported
severity Severe and a successful Remove action. The guest NIC was disconnected
and the guest was shut down after evidence export. That branch was preserved
as `bob-defender-isolated` (`3dd98624-39a8-45fa-b95e-60095e93cc30`). The
fixture did not reach a verified holding state and the wizard had yet to
start. The original evidence is `05-held-mcp/mcp-before.txt`,
`00-mcp-held.png` and `defender-events.txt`. The detection's cause is
unverified. The independent desktop-terminal attempt recorded a running
Defender service and no detection/remediation events in that branch in
`05-held-mcp-retry/defender-retry.txt`. [Follow-up #1018](https://github.com/RoboNater/robomate/issues/1018), [Microsoft's event descriptions](https://learn.microsoft.com/en-us/defender-endpoint/troubleshoot-microsoft-defender-antivirus)

#1018 later traced all three detections to the Run-dialog (Win+R) launch
line of the fixture scripts, not to robomate. See
[the #1018 investigation record](i1018-defender-suspclickfix-20261216.md).

The attempt to add a guest-local HTTPS index for the private-CA test also
recorded `Behavior:Win32/SuspClickFix.G2`. The loopback endpoint did not
become ready. Certificate import and wizard launch were after that readiness
check. The affected branch is isolated and powered off at
`bob-trust-fixture-isolated` (`1cfe4161-cd2e-4b48-bc41-bf64d5d391db`). Raw
evidence is in `07-options/01-fixture.png` and `07-options/defender-events.txt`.
[Second incident on #1018](https://github.com/RoboNater/robomate/issues/1018#issuecomment-7773799568)

The private-CA test was completed on 2026-12-17 with a TLS-intercepting proxy
and Defender-safe launches. With the CA trusted by Windows, the wizard
succeeded with the certificate option on and failed with it off. It also
failed with the option on when the CA was not trusted. See
[the #1019 record](i1019-windows-private-ca-20261217.md).

In the first real-harness branch, Claude Code `2.1.345`, Codex `0.178.0`,
OpenCode `2.5.1` and Antigravity `1.5.32` each returned their version with
exit 0. The preflight `robomate install --list` was interrupted before it
printed the configuration audit. Defender reported the same signature and
successful removal actions on the uv-managed and installed robomate Python
processes. This branch (`bob-harness-precheck-isolated`,
`d01ab63b-b92f-4645-b5de-43fe741f984b`) was isolated and powered off before
launching the wizard. See `08-harnesses/harness-versions.txt` and
`defender-precheck.txt`. The independent `bob-real-harness-prerequisites`
snapshot (`c9ff1285-8fbf-4161-aa9f-65ed201f1a6c`) was derived from
`clean-prerequisites` with the four official portable harnesses staged and
uv and robomate still absent. It contains the rebuilt local EXE and initial
PATH for the staged tools. The clean wizard and fresh-terminal audit passed
on that branch. Defender remained running and the branch recorded no 1116 or
1117 events after the run (`08-harnesses/defender-retry.txt`).
[Follow-up #1018](https://github.com/RoboNater/robomate/issues/1018)

## Handoff

The installer changes add distinct headers to the two custom pages and
show the setup details by default. The rebuilt success and failure cases
verified the visible diagnostics and the Finish log action. The test VM was
powered off for review.

In operator question 1, answered on 2026-12-16 at 17:56 UTC, the operator
accepted the Defender investigation [#1018](https://github.com/RoboNater/robomate/issues/1018)
and private-CA verification [#1019](https://github.com/RoboNater/robomate/issues/1019)
as follow-ups. Installer builds remain manual and produce workflow artifacts.
The operator kept [#993](https://github.com/RoboNater/robomate/issues/993) open
for a separate team PR to add pinned tag and release publishing. That PR may
reuse work from draft [#1011](https://github.com/RoboNater/robomate/pull/1011).

Native Windows validation passed all seven steps of
`uv run --locked python dev/validate.py`, with 3,958 tests passing and 53
skipped. The targeted `uv run --locked pytest tests/test_windows_installer.py`
reported 7 passed and 11 POSIX-only skips. The manual build resolved the full
`c6a434b19d26aaf581eafa628ea5d6de5e52180d` commit and compiled the rebuilt
wizard in run 49806470476.
