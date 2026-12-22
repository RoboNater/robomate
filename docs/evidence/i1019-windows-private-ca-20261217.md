# Windows installer trust with a private CA (#1019)

Implementation agent bob on behalf of RoboNater, 2026-12-17 UTC.

## Outcome

The wizard's "Use Windows certificate trust for uv (corporate proxies)" option
works behind a TLS-intercepting proxy whose private CA only Windows trusts.

- **T1.** With the CA trusted and the box ticked, the wizard reached Finish.
  Every uv and Git request went through the proxy and succeeded.
- **T2.** With the box clear, uv rejected the proxy's certificate and the
  wizard reported Installation Aborted.
- **T3.** With the box ticked but the CA not trusted, uv rejected the
  certificate in the same way. The endpoint therefore depends on the private
  CA.
- The option covers uv only. Git needs Windows trust of its own. The guest's
  Git for Windows already had it. With Git set to OpenSSL trust, the wizard
  failed at the Git fetch (T1g).
- No case found an installer defect. Every failure was reported as a failure.
- No Defender 1116/1117 event was recorded in the guest.

## Environment

| Item | Value |
| --- | --- |
| Host | VirtualBox `7.2.6r172322`, normal account, no elevation |
| VM | `robomate-i993-server2025-clean`: Windows Server 2025 Standard Evaluation, Desktop Experience, build `10.0.26100.32230` |
| Test user | standard user `Robomate993`, auto-logged-in desktop session |
| Wizard | built at `3ccb88d9d79f0f3453193e4e310d679ee8d4f93c` by manual run [50048147225](https://github.com/RoboNater/robomate/actions/runs/50048147225), SHA-256 `2087d76d31337709b7890b5daab8c5460fe2ab8a086b9006d76d9cb19eff4514` |
| uv | standalone `0.12.18` (`x86_64-pc-windows-msvc`); the zip matched the release's published SHA-256 `cae6a3bc25239f83dffb467a4b180508d9da23986c04639ebfa44e43e6a84bff` |
| Git | Git for Windows `2.56.1.windows.2`; `http.sslBackend=schannel` in its **system** config; `http.sslCAInfo` and `http.schannelCheckRevoke` unset |
| Proxy | mitmproxy `12.3.2` (`mitmdump` through `uvx`) on the host, bound to `127.0.0.1:8080` |
| CA | `O=mitmproxy, CN=mitmproxy`, SHA-1 thumbprint `F01F209CF154ED19F7FBB4B7F0DB664FB2B77F71`, generated for this run |
| Baseline | `bob-1019-uv-preinstalled` (`a5b09bb2-e1c7-4338-b789-21681187e6b5`), from `clean-prerequisites` |

## Fixture design

The proxy ended each TLS connection with a certificate issued by the private
CA and fetched the real content, as a corporate proxy does. The CA's private
key stayed in a restricted host directory. Only the public certificate went to
the guest. The host never trusted the CA, and its firewall was not changed.

- `VBoxManage modifyvm --nat-localhostreachable1 on`, set with the VM off, let
  the guest reach the host's loopback at `10.0.2.2`.
- uv was installed in `%USERPROFILE%\.local\bin` before any interception. The
  wizard, verifier and check scripts were copied into the guest at the same
  time.
- The CA was added to the machine root store as Administrator.
- `HTTPS_PROXY` and `HTTP_PROXY` were set to `http://10.0.2.2:8080` as user
  variables. After a full shutdown and boot, a PowerShell window opened on the
  desktop showed both (`desktop-env.txt`).
- The test user's Git had `http.sslBackend=schannel` set globally. On this
  guest that repeated the system setting.

**Readiness and dependence check.** Before the CA was added, Windows
`curl.exe` through the proxy failed with `SEC_E_UNTRUSTED_ROOT` for PyPI and
raw.githubusercontent.com. With the CA added, the untrusted-root error went
away, but `curl.exe` then failed with `CRYPT_E_REVOCATION_OFFLINE`: it could
not reach a revocation list for the proxy's certificates. So this probe showed
the trust change, not a successful download. T1's proxy log supplies the
successful requests.

A proxy addon logged each TLS handshake and response with the client's user
agent and the certificate issuer (`proxy.jsonl`, `proxy-summary.txt`).

## Requests and trust

As observed in T1, except where a case is named. Every certificate presented
was issued by the private CA.

| Request | Client | Trust used | Observed |
| --- | --- | --- | --- |
| uv bootstrap, `astral.sh/uv/0.12.18/install.sh` | MSYS2 curl `8.24.0` | curl's own CA bundle; the option has no effect | T4: rejected, `unable to get local issuer certificate`. Not requested when uv is already installed |
| Python 3.12 download, `releases.astral.sh` | uv | Windows trust with the option | 200. When this host was rejected (T2, T3), uv tried `github.com` and was rejected there too |
| `scripts/install-tool.py`, `raw.githubusercontent.com` | uv | Windows trust with the option | 200 |
| Commit lookup, `api.github.com`, and `pyproject.toml`, `raw.githubusercontent.com` | uv, for `uv tool install git+https://…` | Windows trust with the option | 200 |
| Package index and files, `pypi.org` and `files.pythonhosted.org` | uv | Windows trust with the option | 48 and 96 responses, all 200 |
| robomate source, `github.com` | Git, run by `install-tool.py` and by uv | Git's own configuration; the option has no effect | 6 responses, all 200, with schannel. Rejected with OpenSSL (T1g) |

## Cases

All cases used the wizard build and Windows build above. Evidence paths are
relative to the local #993 preparation folder's `guest-output/bob/`, and are
not committed. Each directory has `setup.log`, `proxy.jsonl`,
`proxy-summary.txt`, `07-result.png`, `pre.txt` and `post.txt` (Defender status
and events), and `state-*.txt`. Times are UTC.

| Case | Setup | Final page and `setup.log` | Proxy log | Defender 1116/1117; intelligence before → after | End snapshot |
| --- | --- | --- | --- | --- | --- |
| **T1** success, `1019-T1-success/` | uv `0.12.18`, CA trusted, Git schannel, box **on** | **Completing robomate Setup** (Finish). `Setup completed for robomate 3ccb88d9…` | All handshakes completed; all responses 200 (table above) | 0; `1.437.1.0` → `1.467.39.0` at 12:36:15, before the wizard opened at 12:40:32. `post.txt` caught Defender restarting; see [below](#defender-status-in-t1) | `bob-1019-T1-success-undone` (`95c59f4d`), after the undo |
| **T2** box off, `1019-T2-checkbox-off/` | As T1, box **off** | **Installation Aborted**, `Setup failed (1)`. uv: `invalid peer certificate: UnknownIssuer` | uv rejected `releases.astral.sh` and `github.com` (`unknown ca`); no response served | 0; `1.437.1.0` → `1.467.39.0` at 12:54:57, before the wizard at 12:59:16 | `bob-1019-T2-checkbox-off` (`269c6e7c`) |
| **T3** CA untrusted, `1019-T3-ca-untrusted/` | As T1 without the CA, box **on** | **Installation Aborted**, `Setup failed (1)`. Log confirms system trust was on, then `invalid peer certificate: UnknownIssuer` | As T2 | 0; `1.437.1.0` → `1.467.39.0` at 13:05:25, before the wizard at 13:09:27 | `bob-1019-T3-ca-untrusted` (`459be4cb`) |
| **T1g** Git without Windows trust (extra), `1019-T1g-git-openssl/` | As T1 with the user's Git set to `http.sslBackend=openssl`, box **on** | **Installation Aborted**. `install-tool.py: step 3 (export pins) failed: git fetch --depth 1 exited 128`, `unable to get local issuer certificate (20)` | uv's Python and `install-tool.py` requests 200; then no Git request was served | 0; `1.437.1.0` → `1.467.39.0` at 13:15:32, before the wizard at 13:19:41 | `bob-1019-T1g-git-openssl` (`0c2b103a`) |
| **T4** no uv (optional), `1019-T4-no-uv/` | From `clean-prerequisites`, uv absent, CA trusted, Git schannel, box **on** | **Installation Aborted**. `Could not bootstrap uv. If your proxy requires Windows certificate trust, install standalone uv first.` | curl rejected `astral.sh` (`unknown ca`) | 0; `1.437.1.0` → `1.467.39.0` at 13:43:33, **after** setup had failed at 13:43:16 | `bob-1019-T4-no-uv` (`72c4e412`) |

After T1, a new PowerShell window opened on the desktop ran
`robomate --help` and `robomate install --list`, both with exit 0. The staged
verifier reported version `0.2.0`, commit `3ccb88d9…`, matching runtime pins
and no pywin32. `UV_SYSTEM_CERTS` was not set in that window: the option
applies to setup only (`new-terminal.txt`).

In T1g Git stopped right after the handshake. With TLS 1.3 the proxy logs that
as a completed handshake with no request, so the rejection is in `setup.log`.

### Attempts and interruptions

- **Guest freezes.** The guest stopped responding twice: during the first
  baseline build (`1019-baseline-attempt1-guest-hang/`, discarded and rebuilt)
  and in T1g after the wizard's result and log had been saved. VirtualBox
  logged a lost heartbeat both times, as in earlier runs (#993, #1018). T1g's
  Defender events were read after a hard power-off and reboot of the same disk.
- **Defender update.** `Update-MpSignature` failed while building the baseline,
  so it kept `1.437.1.0`. In each case Windows then updated itself to
  `1.467.39.0` at the times shown.

### Defender status in T1

T1's `post.txt` (12:49:36) does **not** show Defender active. It reports the
service, antivirus, real-time protection and behavior monitoring as `False`,
with blank intelligence versions. An earlier read, after the terminal check,
wrote to the same file and was overwritten, so no status capture from right
after the wizard survives.

T1's event log, read later from its end snapshot, explains the `False` values
(`1019-T1-defender-timeline/defender-timeline.txt`):

| Time | Event |
| --- | --- |
| 12:36:15 | Intelligence updated to `1.467.39.0` (event 2000) |
| 12:38:05 | Defender service running after the reboot |
| 12:40:32 to 12:46:25 | Wizard, new-terminal check and state read |
| 12:47:44 to 12:49:16 | Undo scripts and final probe |
| 12:49:45 | Defender service stopped and restarted, then again at 12:49:58, while Windows installed Defender platform `4.18.26110.10` |

The service ran without a stop from 12:38:05 to 12:49:45, which covers the
wizard, the terminal check and the undo. From 12:33 to 12:51 the log has no
1116 or 1117 and no event for real-time protection being disabled (5001). Two
5004 events at 12:49:38 and 12:49:41 changed the network inspection setting
and changed it back, just before the restart. This is event-log
evidence, not a status reading from those minutes. The reviewer's independent
T1 has such readings: protection was active after the wizard and after cleanup,
with zero 1116/1117 (`guest-output/charlie/1019-T1/`).

## Defender-safe launches (#1022)

Every fixture followed the
[#1018 recipe](i1018-defender-suspclickfix-20261216.md#safe-recipe-for-scripted-guest-fixtures).
The Run dialog received only the installer's `.exe` path and
`powershell -NoProfile`. Each case's `RunMRU` in `post.txt` confirms this.
Desktop scripts were copied into the guest and typed as `& '<path>'` into the
plain window. Everything else ran through Guest Control. (The undo check used Guest
Control only. Its `RunMRU` still lists a `-Command` line from #993, inherited
from `bob-clean-installed`.)

No guest fixture launch caused a 1116 or 1117 event. T1's desktop terminal ran
Python on `1.467.39.0`, which is newer than the version that detected the
Run-dialog launches in #1018 (`1.467.24.0`). Every status capture shows
protection active except T1's last one, taken during a Defender platform
upgrade ([above](#defender-status-in-t1)). The fixtures never disabled
Defender, and no exclusion or setting was changed or proposed.

**One host event, not from a guest launch.** At 12:04:26 Defender on the
*host* logged 1116 (then 1117, Remove) for `Trojan:Win32/Ceprolad.A`. It
blocked one of the agent's own Bash commands before it ran. The match was the
command line: a long inline script that wrote the fixture files and contained
`certutil`, `curl` and URLs. The same scripts were then saved as ordinary
files, without a detection. Write fixture scripts to files; don't pass them
inline.

## Undoing the changes

Run the first block as the user who ran the wizard, in PowerShell. Skip any
item you had, or still need, for other reasons: uv and its Python installs and
cache may serve other tools, and a real corporate machine needs its CA and
proxy settings. If `setup.log` has no `Installed Python 3.12` line, setup used
a Python you already had, so skip `uv python uninstall`.

```powershell
# robomate: harness entries, then the tool
robomate uninstall --all
uv tool uninstall robomate

# uv's Python 3.12 and download cache, if nothing else uses them
uv python uninstall 3.12
uv cache clean

# the setup log only: robomate keeps its list of hubs in the same folder
Remove-Item "$env:LOCALAPPDATA\robomate\setup.log"

# the PATH entry that setup added, if you don't use uv from this folder
$bin = "$env:USERPROFILE\.local\bin"
$key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment', $true)
$old = $key.GetValue('Path', '', 'DoNotExpandEnvironmentNames')
$new = ($old -split ';' | Where-Object { $_ -ne $bin }) -join ';'
$key.SetValue('Path', $new, $key.GetValueKind('Path')); $key.Close()

# proxy variables and the Git setting, if you added them for this
foreach ($n in 'HTTPS_PROXY', 'HTTP_PROXY') { [Environment]::SetEnvironmentVariable($n, $null, 'User') }
git config --global --unset http.sslBackend
$gitconfig = "$env:USERPROFILE\.gitconfig"
if ((Test-Path $gitconfig) -and (Get-Item $gitconfig).Length -eq 0) { Remove-Item $gitconfig }
```

Then remove the CA from an elevated PowerShell, by its thumbprint:

```powershell
certutil -delstore Root <thumbprint>
```

Sign out and in again so that new programs see the changed variables. The
wizard's certificate option itself leaves nothing to undo.

**What stays.** The block deletes no folder, because these folders can hold
things that this install did not create. Expect to find:

- uv itself, and `uv-receipt.json` in `%LOCALAPPDATA%\uv` if uv's own installer
  put one there.
- `%APPDATA%\uv\python` with uv's bookkeeping files (`.gitignore`, `.lock`,
  `.temp`), and any other Python versions.
- `%LOCALAPPDATA%\robomate`, which also holds robomate's list of hubs
  (`hubs.json`) if you have run one.
- `.gitconfig`, if it has any content.

**Verified as published.** The first block, copied unchanged from this page,
was run in a desktop PowerShell window on a branch of `bob-clean-installed`
with the CA, proxy variables and Git setting added. Marker files stood in for
another Python in `%APPDATA%\uv\python` and for `hubs.json`. Robomate, its
Python 3.12, the cache, the setup log, the PATH entry, the proxy variables and
the empty `.gitconfig` were gone. Both markers and the items listed above
stayed. The CA was then removed (`1019-undo-published-2/`, snapshot
`bob-1019-undo-published-2`, `3ac963a6`).

**Verified in T1.** T1 used helper scripts that differed from the block above:
they deleted the whole `%APPDATA%\uv` and `%LOCALAPPDATA%\uv` folders, and ran
`robomate uninstall` without `--all`, which robomate refused.
`state-3-after-undo.txt` matches `state-0-before.txt` except for the timestamp
and a uv cache folder that the first state check had created, and the probe
failed with `SEC_E_UNTRUSTED_ROOT` again. The helper with `--all` was also run
on its own branch (`1019-undo-check/`, snapshot `7d1f0dc4`).

No harness was installed in the guest, so removing real harness entries was
not exercised. The VM was rolled back to `bob-1019-uv-preinstalled` and is
powered off, and the proxy is stopped.

## What is established, a hypothesis or unknown

**Established** in this guest:

1. The option reaches uv. With the same proxy and CA, uv succeeded with the
   box on (T1) and failed with it off (T2).
2. Success depends on the private CA being trusted by Windows (T1, T3).
3. Git and the uv bootstrap do not use the option (T1g, T4).
4. A certificate failure in uv, Git or curl ends in Installation Aborted with
   the cause in the details and in `setup.log`.

**Hypothesis:** Git accepted the proxy although its revocation list was
unreachable because Git for Windows documents `http.schannelCheckRevoke` as
`best-effort` by default. The setting was unset here. The other values were
not tested.

**Unknown:**

- Proxies that need authentication or a PAC file.
- A CA trusted only in the user's root store, or delivered by Group Policy.
- The optional source checkout and real harness CLIs behind such a proxy.
- Windows 11 client editions.
- The cause of the guest freezes.
