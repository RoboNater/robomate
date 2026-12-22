# Defender `SuspClickFix.G2` in scripted Windows guest fixtures (#1018)

Implementation agent bob on behalf of RoboNater, 2026-12-16 to 2026-12-17 UTC.

## Outcome

The trigger is the **Windows Run dialog (Win+R)**. Defender flags Python
started under a PowerShell whose Run-dialog line itself runs a script
(`-File` or `-Command`). Robomate is not the cause.

- Defender removed Python started under such a PowerShell within about one
  second. This happened with or without `-ExecutionPolicy Bypass`, from a
  local path or `\\VBOXSVR`, with or without `-NoExit`, with or without the
  guest network, and for plain uv-managed CPython with no robomate involved.
- With the same script and the same work, nothing was detected when the
  Run dialog only opened a plain `powershell -NoProfile` (or
  `-NoProfile -NoExit`) and the script invocation was typed into that window.
  Nothing was detected either when the identical `-File` command line was
  started from a desktop shortcut (also an Explorer child) or through Guest
  Control.
- The wizard path an end user follows (desktop shortcut, Explorer parent) ran
  its uv and Python install work with no detection.

The trigger is established and was reproduced in 9 of 9 detected cases,
including the unmodified #993 line (A0).
A safe recipe for scripted guest fixtures is [below](#safe-recipe-for-scripted-guest-fixtures).

## Environment

| Item | Value |
| --- | --- |
| Host | VirtualBox `7.2.6r172322`, normal host account, no elevation |
| VM | `robomate-i993-server2025-clean`: Windows Server 2025 Standard Evaluation, Desktop Experience, build `10.0.26100.32230`, 4 vCPU, 4 GiB RAM, NAT |
| Test user | standard user `Robomate993`, auto-logged-in desktop session |
| Install | robomate wizard install at `e8dc4c8036eb48efb7634ac2609846d6091aaf44`, uv `0.12.18`, uv-managed CPython `3.12.14` |
| Defender | platform `4.18.25080.5`, engine `1.1.26110.10`, security intelligence AV/AS/NIS `1.467.24.0` (last updated 2026-12-15 21:47 guest time) on `bob-clean-installed`. `clean-prerequisites` carries `1.437.1.0`. Real-time protection, behavior monitoring and IOAV protection were on; tamper protection was off; no exclusions; `MAPSReporting=2`, `SubmitSamplesConsent=1`, `CloudBlockLevel=0` (read, never changed) |
| Base snapshot | `bob-clean-installed` (`79314460-d3cb-4ad1-9734-f85e1cf3a297`) for every case except W (`clean-prerequisites`, `46322712-aba4-4d72-b360-641cd69040f8`) |

The intelligence version did not change during any case (read before and
after each case). The guest network adapter was connected for every case
except L. That is how both base snapshots were saved; no isolated snapshot's
adapter was re-enabled.

## Method

Each case restored its base snapshot into a new disposable branch. The host
driver then started the VM headless and waited for the desktop login. It
dismissed the Shutdown Event Tracker with Esc. Through Guest Control as
Administrator it recorded Defender status and the test user's `RunMRU`, and it
enabled Process Creation auditing with command lines (event 4688), on that
branch only. Then it launched the case as described. After the case it read
Defender events 1116/1117, `Get-MpThreatDetection`, the 4688 process
creations and the `RunMRU` again. It shut the guest down and took the
case's end state as snapshot `bob-1018-<case>`.

The case script `Case-HoldMcp.ps1` does the work of the #993
`Hold-TestMcp.ps1`: it starts `robomate mcp` with redirected stdin, runs
`robomate --help`, and holds the MCP for 300 s instead of waiting at
`Read-Host`. It writes its own PowerShell ancestor chain (`Win32_Process`)
before it starts Python. It also records the process's descendants 3 s after
`--help`, and whether the MCP exited early. `Case-PlainPython.ps1` starts the
uv-managed `python.exe -c "import time; time.sleep(170)"` instead.
`Case-NonPython.ps1` runs `ping -n 80 127.0.0.1`, `uv --version` and
`git --version`.

Case A0 instead runs the unmodified #993 `bob-harnesses\Hold-TestMcp.ps1`
with the original #993 line. That script writes to the fixed path
`\\VBOXSVR\robomate993-output\bob\05-held-mcp`. To keep it from overwriting
the #993 evidence, A0's branch pointed its `robomate993-output` share at the
fresh host directory `guest-output/bob/1018-A0-original-line/share/` before
boot. The powered-off current state was mapped back afterwards. A0's process
chain comes from the 4688 events.

Local launches used a copy placed in `C:\Users\Robomate993\bob-1018\` with
`guestcontrol copyto` before the launch. Scripts and host drivers are in
`guest-input/bob-1018/` of the local #993 preparation folder. Raw evidence is
in `guest-output/bob/1018-*/` (`host.txt`, `pre.txt`, `post.txt`,
`case.txt`, `chain-powershell.txt`, `descendants.txt`, screenshots), and
`guest-output/bob/1018-SUMMARY.txt` lists every case. None of it is
committed.

## Cases

Times are UTC. "Run dialog" means Win+R, the line typed with
`keyboardputstring`, then Enter. `Case.ps1` stands for `Case-HoldMcp.ps1`.
Every detection was `Behavior:Win32/SuspClickFix.G2`, Severe, Action Remove,
completed successfully, on the uv-managed
`cpython-3.12.14-windows-x86_64-none\python.exe` and, where robomate ran, the
tool's `uv\tools\robomate\Scripts\python.exe`.

| Case | Launch method and command line | Parent chain of the script's PowerShell (from `chain-powershell.txt` / 4688) | Events 1116/1117, intelligence | End snapshot | Result |
| --- | --- | --- | --- | --- | --- |
| A0 | Run dialog, the original #993 line unchanged: `powershell -NoProfile -NoExit -ExecutionPolicy Bypass -File "\\VBOXSVR\robomate993-input\bob-harnesses\Hold-TestMcp.ps1"` | `explorer.exe` → `powershell.exe` → `robomate.exe mcp` / `robomate.exe --help` → `Scripts\python.exe` → base `python.exe` (4688) | 6 / 4, first 02:39:07, 1 s after the MCP started; `1.467.24.0` | `edb58cbc` | **Detected**, as in #993 incident 1. The script's own `mcp-before.txt` stops before "MCP is alive", and `mcp-after.txt` reads `MCP PID 1332 exited with 0`, the same pattern as the #993 files. `1018-A0-original-line/` (pre/post and the script's output under `share/bob/`) |
| A | Instrumented recreation of A0: the same Run-dialog line running `Case.ps1` instead: `powershell -NoProfile -NoExit -ExecutionPolicy Bypass -File "\\VBOXSVR\robomate993-input\bob-1018\Case.ps1" -Case …` | `explorer.exe` → `powershell.exe`; MCP: → `robomate.exe` → `Scripts\python.exe` → base `python.exe` | 6 / 4, first 22:46:41, 1 s after the MCP started; `1.467.24.0` | `8e2125e4` | **Detected.** MCP and `--help` Python removed; MCP gone within 12 s. `1018-A-runbox-bypass-unc/` |
| B | Run dialog: as A without `-ExecutionPolicy Bypass` | `explorer.exe` → `powershell.exe` (script refused) | 0 / 0; `1.467.24.0` | `129bd728` | Not a trigger test: RemoteSigned refused the unsigned UNC script ("not digitally signed"), so no Python started. `1018-B-runbox-nobypass-unc/02-end.png` |
| C1 | Run dialog: `powershell -NoProfile -NoExit -ExecutionPolicy Bypass -File "C:\Users\Robomate993\bob-1018\Case.ps1" -Case …` | as A | 7 / 4, first 23:11:54; `1.467.24.0` | `026c7200` | **Detected.** A local path does not avoid it. `1018-C1-runbox-bypass-local/` |
| C2 | Run dialog: as C1 without `-ExecutionPolicy Bypass` | as A | 6 / 4, first 23:16:58; `1.467.24.0` | `db8c04d8` | **Detected.** `Bypass` is not needed. `1018-C2-runbox-nobypass-local/` |
| D | Run dialog: `powershell -NoProfile`, then typed into that window: `& 'C:\Users\Robomate993\bob-1018\Case.ps1' -Case …` | `explorer.exe` → `powershell.exe -NoProfile` | 0 / 0; `1.467.24.0` | `977b9550` | **Clean.** MCP alive for the full 300 s hold. `1018-D-typed-plain-local/` |
| E | Guest Control as `Robomate993` (`--profile`): `powershell.exe -NoProfile -ExecutionPolicy Bypass -File \\VBOXSVR\robomate993-input\bob-1018\Case.ps1 -Case …` | `wininit.exe` → `services.exe` → `VBoxService.exe` → `VBoxService.exe` → `powershell.exe` | 0 / 0; `1.467.24.0` | `e7366a86` | **Clean.** MCP held 300 s. `1018-E-guestcontrol-bypass-unc/` |
| F1 | Run dialog: `powershell -NoProfile -File "C:\Users\Robomate993\bob-1018\Case.ps1" -Case …` (no `-NoExit`) | as A | 7 / 3, first 00:04:18; `1.467.24.0` | `0abb074e` | **Detected.** `-NoExit` is not needed. `1018-F1-runbox-file-noNoExit-local/` |
| F2 | Run dialog: `powershell -NoProfile -NoExit`, then the typed invocation as D | `explorer.exe` → `powershell.exe -NoProfile -NoExit` | 0 / 0; `1.467.24.0` | `386acdba` | **Clean.** `-NoExit` alone does not trigger it. `1018-F2-runbox-noexit-typed-local/` |
| G | Run dialog: as C2 with `-ShortOnly -HoldSeconds 60` (only `robomate --help`, no MCP) | as A; `--help`: → `robomate.exe` → `Scripts\python.exe` → base `python.exe` | 4 / 2, first 00:08:33; `1.467.24.0` | `fc09aa0d` | **Detected**, yet `--help` printed and exited 0 before removal. A short-lived run can look clean unless the event log is read. `1018-G-runbox-file-helponly-local/` |
| H | Run dialog: `powershell -NoProfile -NoExit -File "C:\Users\Robomate993\bob-1018\Case-PlainPython.ps1" -Case …` | `explorer.exe` → `powershell.exe` → base `python.exe -c "import time; time.sleep(170)"` | 2 / 1, first 00:36:21, 1 s after start; `1.467.24.0` | `1b3ba5ec` | **Detected** with no robomate code involved. Python exited within 8 s instead of 170 s. `1018-H-runbox-file-plainpython-local/` |
| I | Run dialog: as H with `Case-NonPython.ps1` (`ping` for 80 s, `uv --version`, `git --version`) | `explorer.exe` → `powershell.exe` → `PING.EXE`, `uv.exe`, `git.exe` | 0 / 0; `1.467.24.0` | `a42bddc7` | **Clean.** Non-Python children ran to completion under a triggering line. `1018-I-runbox-file-nonpython-local/` |
| J | Run dialog: `powershell -NoProfile -NoExit -Command "& 'C:\Users\Robomate993\bob-1018\Case.ps1' -Case …"` | as A | 6 / 4, first 00:57:28; `1.467.24.0` | `8085be15` | **Detected.** `-Command` triggers it as `-File` does. `1018-J-runbox-command-local/` |
| K | Desktop shortcut `K1018 hold.lnk` (target `powershell.exe`, arguments `-NoProfile -NoExit -File C:\Users\Robomate993\bob-1018\Case.ps1 -Case …`), selected on the desktop and opened with Enter. The `.lnk` was created through Guest Control. | `explorer.exe` → `powershell.exe` (same command line as C2) | 0 / 0; `1.467.24.0` | `c3070456` | **Clean.** MCP held 300 s. An Explorer parent and the `-File` line are not enough without the Run dialog. `1018-K-shortcut-file-local/` |
| L | Run dialog: as C2, with the guest NIC disconnected (`setlinkstate1 off` at boot; guest reported `Disconnected`) | as A | 6 / 4, first 01:49:09; `1.467.24.0` | `14b1699a` | **Detected offline.** This is local behavior monitoring, not a cloud verdict. `1018-L-runbox-file-local-nicoff/` |
| W | End-user path from `clean-prerequisites`: desktop shortcut "Robomate installer" opened with the keyboard, then Enter through Welcome, License, Environment, Options. Setup completed. | `explorer.exe` → `robomate-setup-e8dc4c8036eb.exe` → its uv and Python children | 0 / 0; `1.437.1.0` | `2e721a63` (live) | **Clean**, but on older intelligence. The Start-search terminal step did not open a window, so no MCP hold ran. `1018-W-wizard-enduser/` |
| W2 | As W, from `bob-clean-installed` (reinstall of the same build). Setup completed. | `explorer.exe` → `robomate-setup-e8dc4c8036eb.exe`; 40 Python-related 4688 entries during install | 0 / 0; `1.467.24.0` | `d2c36440` | **Clean** on the detecting intelligence. As in W, the terminal step did not open; D, F2 and K cover the desktop terminal. `1018-W2-wizard-enduser-installed/` |

Two attempts were set aside and not counted. They were not detections; each
was rerun:

- `1018-C1-attempt1-boot-stall/`: the guest stopped at a black screen with no
  login after 300 s.
- `1018-D-attempt1-guest-hang/`: the guest clock froze about 2 minutes into
  the hold, with the host down to about 1 GB of free RAM. Its live snapshot
  was deleted.

Case G's guest also stopped responding after the script finished. Its
evidence was collected after a hard power-off and reboot of the same disk
(`host.txt`).

## What is established, what is a hypothesis, what is unknown

**Established** (reproduced in this guest at intelligence `1.467.24.0`):

1. Defender detects and removes Python under a PowerShell started from the
   Run dialog whose line runs a script with `-File` (A0, A, C1, C2, F1, G, H, L)
   or a command with `-Command` (J). It does so within about one second of
   Python starting, including for a single short `robomate --help` (G).
2. The trigger needs the Run dialog. The same command line from a desktop
   shortcut (K, Explorer parent) or Guest Control (E) is clean. So is the same
   work typed into a Run-dialog PowerShell whose line runs nothing (D, F2).
3. `-ExecutionPolicy Bypass`, the `\\VBOXSVR` path, `-NoExit`, the held MCP,
   robomate itself and the guest network are not needed (C2, C1, F1, G, H,
   L). Without `Bypass`, an unsigned `\\VBOXSVR` script is refused before
   any Python runs (B).
4. Python is the process that is acted on. `ping`, `uv` and `git` under a
   triggering line were not (I).
5. Users following the wizard path are not affected: W2 ran the install's
   Python work with no detection at `1.467.24.0`.

**Re-reading the #993 incidents** with this result (from the #993 Codex
session log):

- Incident 1 (13:41 UTC) used the A0 line, which reproduced it unchanged.
- Incidents 2 (14:15) and 3 (14:30) were Run-dialog launches of a **local**
  script **without** `Bypass`:
  `powershell -NoProfile -NoExit -File "C:\Users\Robomate993\Run-TrustWizard.ps1"` and
  `... -File "C:\Users\Robomate993\Stage-Harnesses.ps1"`.
  In incident 3 the detected `robomate install --list` was typed later into
  that same window. Everything run from such a window counts.
- The 14:45 "counterexample" launched a newer `Stage-Harnesses.ps1` that
  starts no Python, which is consistent with I.
- The 13:37 "counterexample" (`Audit-NewBuild.ps1` on branch `04-supported`)
  used the A line, but that branch's Defender log was never read before it was
  shut down 90 s later. Case G shows that such short commands finish their
  output even when detected. It is therefore unverified, not a counterexample.
- The clean #993 retries opened `powershell -NoProfile` from the Run dialog
  and typed the commands, as in D.

**Hypothesis** (consistent with the cases, not verified against Defender's
internals): the `G2` behavior signature ties a process the Run dialog started
to its `RunMRU` entry (the Run dialog records each line under
`HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\RunMRU`, seen in
every `post.txt`). It then treats script-interpreter descendants as a ClickFix
paste-and-run chain when the recorded line itself runs a script or command.

**Unknown:**

- Which exact line patterns qualify, for example `-EncodedCommand`,
  `cmd /c`, `mshta`, or a Run line that starts `python.exe` directly.
- Whether other interpreters (node, wscript) are acted on.
- Whether earlier or later intelligence versions behave the same. W ran on
  `1.437.1.0` without a Run-dialog script line, so it says nothing about that
  version.
- Whether Windows 11 client editions behave the same.

## Safe recipe for scripted guest fixtures

For #1019 and later Windows guest runs. It keeps Defender fully enabled.
Exclusions or disabling protection are never the fix.

1. **Never type a line that runs code into the Run dialog** (Win+R). That
   means no `powershell -File …`, `powershell -Command …`, `-EncodedCommand`,
   or a script path. The only Run-dialog lines a fixture uses are an
   executable to open with nothing to run (`powershell -NoProfile`,
   optionally `-NoExit`) or an installer `.exe` path.
2. **Desktop-session fixtures** (a held MCP the wizard must see, a desktop
   terminal check):
   - Copy the script into the guest with
     `VBoxManage guestcontrol <vm> copyto --username <test user> --passwordfile <file> --target-directory 'C:\Users\<user>\<dir>\' <host script>`.
   - Open Win+R, `powershell -NoProfile`, Enter.
   - Type `& 'C:\Users\<user>\<dir>\<script>.ps1' <args>` into that window,
     then Enter.
   - Local copies run under the default RemoteSigned policy without `Bypass`.

   (Cases D and F2.)
3. **Fixtures that don't need the interactive desktop**: run them through
   Guest Control as the test user, as in the HANDOFF recipe
   (`guestcontrol run --username <user> --passwordfile <file> --profile --exe powershell.exe -- -NoProfile -ExecutionPolicy Bypass -File <script>`).
   Case E.
4. A desktop shortcut whose target runs the script is also clean (case K).
   Use it only if a fixture needs an Explorer-started process.
5. **Treat a window opened by a code-running Run line as tainted** for its
   whole lifetime. Commands typed into it later are also affected (incident
   3). Close it and open a plain one.
6. **Read Defender events at the end of every scripted case**, as
   Administrator through Guest Control:
   `Get-WinEvent -FilterHashtable @{LogName='Microsoft-Windows-Windows Defender/Operational'; Id=1116,1117; StartTime=<case start>}`.
   Also record `Get-MpComputerStatus` signature versions. A detected
   short-lived command can still print normal output and exit 0 (case G).
   `guest-input/bob-1018/Collect-1018.ps1` does both.

## Robomate changes

None. The detection follows the launch context chosen by the test harness:
plain CPython (case H) is treated the same as robomate, and the same robomate
commands are clean outside that context. No robomate process-launch pattern is
involved. The installer and publishing workflows were not changed.

The fixture-side follow-up is tracked in
[#1022](https://github.com/RoboNater/robomate/issues/1022): applying the safe
recipe to the #1019 fixture and to the operator-held preparation guides, plus
the open questions above.

## Constraints kept

- Defender stayed enabled with real-time and behavior monitoring in every
  case. No exclusion, disabled protection, sample submission,
  false-positive report or cloud-protection or sample-submission change was
  made. The existing settings were only read.
- `clean-prerequisites`, `bob-clean-installed`, the three `*-isolated`
  snapshots and `bob-real-harness-prerequisites` were only restored from,
  never modified. The powered-off #993 current state was kept first as
  `bob-i993-final-state` (`a2310471`). Each case's end state is a new
  `bob-1018-*` snapshot. A0's branch alone used a redirected output share, as
  described under Method.
- All VM control ran on the host under the normal account. The VM is powered
  off.
