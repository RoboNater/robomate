# M3 certification evidence: AntiGravity CLI 1.5.25 (Linux)

Operator-driven run on `gitlab-box` (Lane 4, Session 1, #662). **Status: not yet run.** Outcomes below are placeholders.

## OS and mode

- Ubuntu 24.04.5 LTS, kernel 6.8.0-151, x86_64.
- AntiGravity CLI 1.5.25, mode `headless` (the mode ordinary runs auto-start with: `launch_mode(..., interactive=False)`).

## Tuple

| Field | Value |
|---|---|
| robomate | `506376b17b42eef007490871faa6112142d9b744` (installed with `scripts/install-tool.py --ref`) |
| Harness version | 1.5.25 |
| Mode | `headless` |
| Model / effort | `gemini-4-neon` / `medium` |
| Provider | `google` |
| Grant profile | `antigravity-linux-skip-permissions-v1` |
| Token probe | `guide-only` |
| GitLab host | `gitlab-box.local` (GitLab CE 19.6.2) |
| gh / glab / uv / git / Python | 2.106.0 / 1.135.0 / 0.13.7 / 2.43.0 / 3.12.3 |

`robomate install antigravity --list` and the native version command, recorded before the first attempt:

```
TODO
```

## Commands

```sh
robomate certify antigravity --mode headless --provider google --model gemini-4-neon --effort medium \
  --grant-profile antigravity-linux-skip-permissions-v1 --token-probe guide-only --gitlab-host gitlab-box.local
```

## Outcomes

| Attempt | Report | Result | Cycles / elapsed | Idle hold | Forge checks | Token read boundary | Notes |
|---|---|---|---|---|---|---|---|
| 1 | TODO | TODO | | | | | |
| 2 | TODO | TODO | | | | | |
| 3 | TODO | TODO | | | | | |

## Excluded attempts

None yet.

## Cleanup

TODO

## Report excerpts

TODO
