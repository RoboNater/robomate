# Windows installer validation for v0.3.0-rc.1

## Candidate

The annotated tag `v0.3.0-rc.1` resolves to
`de7092f78d3d7be878cccd8800561398e6eac86e`, the merge commit of
[#1027](https://github.com/RoboNater/robomate/pull/1027). Its root
`pyproject.toml` has `project.version = "0.3.0"`.

[Tag Release run 50184382763](https://github.com/RoboNater/robomate/actions/runs/50184382763)
was the only run for the tag. It passed on attempt 1, printed the full
candidate SHA as `ROBOMATE_SHA`, and created the
[`v0.3.0-rc.1` pre-release](https://github.com/RoboNater/robomate/releases/tag/v0.3.0-rc.1)
with `robomate-setup-0.3.0-rc.1.exe`.

The [Publish Installer workflow](https://github.com/RoboNater/robomate/actions/workflows/publish-installer.yml)
had no runs when checked for the candidate. The command
`gh run list --repo RoboNater/robomate --workflow publish-installer.yml --json headBranch,headSha,conclusion,url,databaseId,event,status`
returned `[]`, so there is no Publish Installer run URL for this release.
Tag Release used its `GITHUB_TOKEN` to create the pre-release. GitHub suppresses
the resulting workflow trigger, as described in [#1026](https://github.com/RoboNater/robomate/pull/1026).

| SHA-256 source | Digest |
| --- | --- |
| Tag Release build log | `8d2fdf93046acf613e1a9e5ff6b2332198bab65a6ed09b08ef65db790cfc6083` |
| Downloaded pre-release EXE | `8d2fdf93046acf613e1a9e5ff6b2332198bab65a6ed09b08ef65db790cfc6083` |

The release asset metadata reported the same digest. The VM checks also
hashed the staged EXE before marking and launching it.

## Windows desktop checks

The tests ran on December 17, 2026 local time in VirtualBox 7.2.6 on
`robomate-i993-server2025-clean`, with Windows Server 2025 Standard Evaluation
Desktop Experience, build `10.0.26100.32230`. The standard desktop user
`RBM993\Robomate993` ran both wizards and opened a fresh
`powershell -NoProfile` after clicking **Finish**. Each case started on a new
snapshot branch.

| Case | Baseline and branch | Result |
| --- | --- | --- |
| R1 clean install | `clean-prerequisites` (`46322712-aba4-4d72-b360-641cd69040f8`) → `bob-w3008-r1-clean-start` (`f0cd4a86-4843-42e0-9524-6b1e9ecccf44`) | Git and MSYS2 were present, and uv and robomate were absent. The wizard bootstrapped uv 0.12.18 and Python 3.12.14 and reached **Finish** with the default options. A fresh terminal reported `robomate 0.3.0 (de7092f78d3d7be878cccd8800561398e6eac86e)`. Both `robomate --help` and `robomate install --list` exited 0. The list showed all six harnesses as `NOT DETECTED` on the clean profile. The regenerated staged verifier exited 0 and reported the candidate commit, matching runtime lock pins and absent pywin32. |
| R2 upgrade | `bob-clean-installed` (`79314460-d3cb-4ad1-9734-f85e1cf3a297`) → `bob-w3008-r2-upgrade-start` (`d82559eb-c08a-46dd-9219-e112fe5b6c41`) | The Guest Control baseline check reported `robomate 0.2.0 (e8dc4c8036eb48efb7634ac2609846d6091aaf44)`. The wizard upgraded it in place and reached **Finish**. A fresh desktop terminal reported `robomate 0.3.0 (de7092f78d3d7be878cccd8800561398e6eac86e)`. |

For each case the staged EXE had a `Zone.Identifier` stream with
`ZoneId=3`. From the desktop, Win+R opened the installer path. SmartScreen
showed **Windows protected your PC** and warned about an unrecognized app.
Tab, then Enter opened **More info**, which showed the candidate filename
and **Unknown publisher**. Two more Tab presses focused **Run anyway**.
Enter opened the wizard.

Defender's antivirus and real-time protection were enabled before and after
each case. R1 recorded zero events 1116 or 1117 from 23:44:30 to 23:56:30 UTC
on December 17. R2 recorded zero events 1116 or 1117 from 00:00:27 to 00:06:44
UTC on December 18. The security intelligence versions were `1.437.1.0` for
R1 and `1.467.24.0` for R2.

## Local evidence and undo

The preparation folder's `guest-output/bob/w3008-candidate/` contains the
EXE, Tag Release log, and staged verifier. The verifier was regenerated with
`git archive` at the candidate commit and
`uv export --locked --no-dev --no-emit-workspace --no-hashes` at that commit.

- `guest-output/bob/w3008-r1/` contains `staging.txt`, the initial SmartScreen
  prompt and details (`04-smartscreen-prompt.png`,
  `06-smartscreen-more-info.png`), the default options and Finish screenshots,
  `setup.log`, `new-terminal.txt`, `help.txt`, `install-list.txt`,
  `verify-installed.txt`, and the Defender pre/post logs.
- `guest-output/bob/w3008-r2/` contains `staging.txt`, `baseline.txt`,
  the SmartScreen prompt and details (`03-smartscreen-prompt.png`,
  `04-smartscreen-details.png`), `09-finish.png`, `setup.log`,
  `new-terminal.txt`, and the Defender pre/post logs.

To undo the test installations, export the evidence and shut down the guest
normally. With the VM powered off, use VirtualBox Snapshot Restore on
`clean-prerequisites` for the original clean profile or `bob-clean-installed`
for the original 0.2.0 installation. Keep the original snapshots and any
snapshots used by linked clones. The output share is on the host and stays
available after a restore.

For independent review, download the EXE again with
`gh release download v0.3.0-rc.1 --repo RoboNater/robomate --pattern '*.exe'`,
then compare `Get-FileHash -Algorithm SHA256` with both digests above and the
Tag Release log. Repeat R1 on linked clone `robomate-w3008-charlie` from
`clean-prerequisites` while Bob's VM is off. Check the Mark of the Web,
SmartScreen, **Finish**, and the full commit in a fresh desktop terminal.
