# robomate MVP — Spec & Implementation Plan

Design of record for **robomate** (`RoboNater/robomate`), the successor to the robo-agents
proof of concept. The repository is seeded with the PoC files; [`docs/poc-spec.md`](poc-spec.md)
is frozen as the PoC's historical design, and everything it established stays in force unless
this document changes it. Bare issue numbers such as #8 refer to robomate issues; issues in
`RoboNater/robo-agents`, where the PoC was built, are written robo-agents #N, except in
Appendix A, which lists robo-agents issues and says which of them carry over.
[`docs/robo-agents-issues.md`](robo-agents-issues.md) maps each carried issue to its robomate
number. PoC lessons are in [`docs/poc-lessons.md`](poc-lessons.md), exported from
robo-agents #57; the PoC's README is [`docs/poc-readme.md`](poc-readme.md).

**Naming.** Repository, Python distribution, CLI, MCP server name, and skill are all
`robomate`. Tools appear to agents as `robomate` tools (e.g. `mcp__robomate__join` in Claude
Code). robomate ships no short alias; operators may add their own (e.g. `alias rb=robomate`).

---

## 1. Goals / non-goals

**MVP success statement**
> The MVP succeeds when the operator can, on a GitHub repository and on a self-hosted
> GitLab project, start one hub with one command, bring up an orchestrator and two workers
> on any certified harnesses with a one-line "join" prompt each, submit a statement of work,
> and receive a merged PR/MR whose leftover review findings are each filed, noted, or
> dropped with a recorded reason — with no generated
> launch commands, no hand-edited per-run configs, no human prompts to workers after join,
> and recovery from a restart of the hub or any single agent.

**Goals — the three pillars**
1. **Ease of use.** `robomate up` in a checkout, agents join by name and role, `robomate submit`
   the work. robomate provisions workspaces, serves instructions, and reports status.
2. **Harness breadth.** Any MCP-capable harness can take any role with any model and effort
   setting. One static install per harness, at user or project scope. Support is measured by
   a conformance test, not asserted.
3. **GitLab.** GitHub and GitLab (including a self-hosted instance) with the same workflow
   invariants: SHA-bound review and merge, stale-base detection, CI gate.

**Carried-over quality goals** (issues from PoC use that bite daily): runs never end `done`
unmerged, and leftover findings are dispositioned without the operator chatting with agents;
restarts and laptop standby don't strand a run; token usage per run is measured and reduced.

**Non-goals (MVP)**
- Multiple users or teams; per-agent credentials; cloud-hosted harnesses (Devin Cloud, RooMote).
- Concurrent workflows in one hub (runs are sequential; a queue is in scope).
- Hub-mediated forge operations. Agents run `gh`/`glab` themselves (§10).
- Dashboard, epics/boards, assignment from a UI, a PM/lead agent (§16).
- Non-PR deliverables (robo-agents #102).

**Principles** (PoC principles plus what PoC use taught)
1. **The hub waits; agents are disposable.** Durable state lives in the hub. Every
   assignment is self-contained (references + statement of work hash), so an agent session
   can be restarted or cleared between tasks at no loss.
2. **Instructions come from the hub.** Tool descriptions, the `join` response, and served
   guides for joined agents. Denise's operator-assistant guide is also available locally
   so diagnosis works without the hub (§5.1). No role depends on a harness-specific
   skill mechanism.
3. **Agents drive the forge CLIs.** They can read `--help`, react to errors, and iterate.
   The hub reads forge facts for the merge gate; it does not perform forge writes.
4. **The hub checks facts; agents make judgment calls and record them.** A close-out rule
   either is checked in code (merge state) or is forced into a typed, validated result (every
   leftover finding dispositioned) — never left to prose
   ([`docs/poc-lessons.md`](poc-lessons.md): "what no step verifies, no one does").
5. **The joined team leaves the operator's checkout alone.** That is the checkout that owns
   the hub (§4): the main checkout or a linked worktree. Every joined agent, including the
   orchestrator, works in its own generated worktree (§6). Denise is an operator assistant
   outside that team; any repair to the owning checkout follows the separate authority
   rules in §5.1.
6. **Evidence belongs to its run** ([`docs/poc-lessons.md`](poc-lessons.md)). Runs have
   identity and a manifest by default.
7. **Nothing enters an agent's context that it doesn't need.** Payload size is a design
   constraint, not a later optimization.

---

## 2. The MVP experience

Install or upgrade robomate once per machine with one command that applies the
revision's locked runtime pins, excludes pywin32 on every platform and verifies
the tool environment:
`uv run --no-project https://raw.githubusercontent.com/RoboNater/robomate/main/scripts/install-tool.py`.
The script from `main` must support older releases. It prints the selected
ref and commit, choosing the highest numeric final `vX.Y.Z` tag by default,
ignoring candidates and announcing a fallback to `main` if none exists.
It refuses possible downgrades unless given an explicit `--ref` (use
`--ref main` for newest code). Installation never downgrades hub databases.
[Tool install and upgrade](user-guide.md#install-robomate-as-a-tool)

```sh
# Install one static user-level MCP entry per harness (see the user guide).
cd ~/src/my-repo && robomate up --agents alice,bob,charlie  # dedicated terminal
# Start each harness in its assigned worktree and send one line:
#   "Join robomate as alice, orchestrator."
#   "Join robomate as bob, implementer."
#   "Join robomate as charlie, reviewer."
robomate submit sow.md     # or: robomate submit --issue 42 ; further submits queue up
robomate status            # hub name, checkout, repo, URL, agents, phase, PR/MR, gate, open questions
robomate report            # current draft or latest final report
robomate inbox             # questions for you; answer with: robomate answer 3 "yes, file it"
robomate log --timeline [--notes]  # drill down; --notes shows labelled agent text; --tail N shows the newest
```

Alice's join response supplies the next steps for starting a queued run. The
[user guide](user-guide.md) covers the manual and scripted starts.

- `robomate up` runs in a checkout: the main checkout or a linked worktree. The hub belongs
  to that checkout (§4). A second team working in the same repository at the same time
  starts its own hub from another worktree, e.g.
  `git worktree add ../my-repo-feature && cd ../my-repo-feature && robomate up`. The two
  hubs have separate state, tokens, ports, agents, and queues; they share what every
  worktree of a repository shares: git objects, refs, ordinary config, hooks, and the
  remote (§6).
- `robomate up` detects the checkout, origin, forge, and default branch; runs preflight
  before serving. `--forge github|gitlab` overrides detection and is recorded in `hub.json`.
  An unknown forge warns that `check_merge_gate` uses the GitHub gate. GitLab startup checks
  are listed in §10; CI presence and merge-policy compatibility are checked where the policy
  is known (`submit` in M2, from the hub's shared functions, strict refuse incl. Unsupported
  settings; a hub without origin refuses submit). Prints the hub name, its state
  location, the hub URL, and join lines.
- For CLI harnesses, `robomate workspace bob` (or `robomate up --agents bob,charlie`) creates the agent's
  worktree and prints the path to start the harness in. IDE harnesses open that folder.
- The statement of work can also be pasted to the orchestrator in chat; `robomate submit` is
  preferred because it is stored byte-for-byte (§7.1).
- **Help on demand (M7, alongside M2).** `scripts/start-run.py` prints a run-specific
  `agent-launcher.py doctor` command once the team has joined, as well as at the end.
  The operator can run it in another terminal to
  open an interactive consultation with the selected run's context, even when the hub
  is down. Team startup and orchestration proceed independently. See §5.1 and the
  [M7 plan](development/implementation-plan-mvp-m7-denise.md).

---

## 3. Architecture

```
 operator terminal                  per-checkout hub (robomate up)
 ┌───────────────┐  HTTP (local)  ┌───────────────────────────────────────────┐
 │ robomate      │───────────────▶│ hub daemon: HTTP A2A (workers)            │
 │ status/submit │                │           + JSON-RPC (orchestrator, CLI)  │
 │ inbox/report  │                │ SQLite state: <worktree_root>/<hub>/state │
 └───────────────┘                │ worktree manager · merge-gate adapters    │
                                  └───────────▲───────────────▲───────────────┘
                                              │ HTTP          │ HTTP
 any harness ─ stdio MCP ─▶ robomate mcp ─────┘               │
 (alice)                    bridge: heartbeat, discovery      │
 any harness ─ stdio MCP ─▶ robomate mcp ─────────────────────┘  (bob, charlie, …)
```

**Changes from the PoC**

| PoC | MVP |
|---|---|
| Hub runs inside Alice's stdio MCP process | Hub is a standalone process started by `robomate up`; the orchestrator is an ordinary client |
| `worker-mcp` for workers; Alice speaks MCP to the hub directly | One bridge, `robomate mcp`, for every role; it discovers the hub, carries the heartbeat, and relays tool calls over HTTP |
| Identity, workspace, token baked into per-agent env and config | Static MCP entry; identity and role given at `join`; token found by discovery |
| Full clone per worker, generated before launch | Worktree per agent, created by the hub on demand; clone fallback for other hosts/OS |
| Alice's goal and policy in her kickoff prompt | Statement of work submitted to the hub, stored verbatim with its SHA-256 (#9) |
| Alice instructions in a Claude Code skill | `guides/orchestrator.md` served by the hub; any harness can orchestrate |
| One workflow per hub state dir, fresh state per run | Persistent per-checkout hub; sequential workflows with history and a queue, per hub |
| Close-out rules in skill prose; operator reads agents' close-out reports and asks follow-ups in chat | Hub-built close-out task with a typed result, a rendered run report, and a `done` check on merge state (§7.3) |

The worker A2A protocol (§4.1 of the PoC spec) and the typed result schemas (§4.4) are
unchanged. Wire `hub.schema_version` stays 1 unless a typed body changes shape.

---

## 4. Local layout, discovery, multiple hubs

**Ownership.** A hub belongs to the **checkout** where `robomate up` runs: the main
checkout or a linked worktree, as `git rev-parse --show-toplevel` reports it from any
directory inside. Hubs are therefore scoped per checkout, not per repository (§14), and
one repository can have several hubs at once, one per checkout that ran `up`. The
repository is still the unit for git: every hub records the absolute
`git rev-parse --git-common-dir`, and git operations (worktrees, fetch, refs) go through
that shared common directory. A repository whose common directory is a **bare
repository** with linked worktrees is supported: `up` runs in one of its linked
worktrees. `up` in the bare directory itself, which has no working tree, is refused.

**Remote hosts.** A remote bridge uses an explicit `ROBOMATE_HUB_URL` and
`ROBOMATE_TOKEN_FILE` in its launch environment; the installed static MCP entry
contains no token. On the agent host, `robomate workspace <name> --clone <path>
--hub-url URL --token-file F` rejects unexpanded variables and placeholders naming
the offending flag, probes `/healthz` and the agent card, and requires its advertised
URL to equal `<hub-url>/a2a`. It authenticates to `/whoami` to obtain the hub's origin.
All these checks precede directory creation or clone writes; an unreachable hub or
card mismatch refuses without writing. The origin is cloned with the agent host's
git and credentials, independently of the hub host's filesystem (§6).

**Repository names.** Paths derived from the repository use `<parent>` and `<repo>`,
computed from the git common directory *D*: if *D*'s name starts with `.` (`.git`, or a
`.bare` beside the worktrees), use the directory that contains it instead. `<repo>` is
that directory's name with any trailing `.git` removed, and `<parent>` is its parent.
So `~/src/my-repo/.git`, `~/src/my-repo.git` (bare), and `~/src/my-repo/.bare` (bare)
all give `<parent>` = `~/src` and `<repo>` = `my-repo`.

**Hub name.** Each hub has a short **name**, unique among the hubs of its repository. It
appears in paths (§6), branch names, listings, and hub selection; `hub_id` stays the
identity key and never changes.
- **Derived** at the first `up` from the owning checkout's directory name: lowercased,
  each run of characters outside `a-z`, `0-9`, `-`, `_` replaced by `-`, cut to 40
  characters, then leading and trailing `-` and `_` dropped. A derived name that still
  fails validation is refused with a request for `--name`.
- **Validated**, derived or given, against `^[a-z0-9]([a-z0-9_-]{0,38}[a-z0-9])?$`, which
  keeps it safe as one path component on Windows and Linux and as one component of a git
  ref (no `.`, `/`, `..`, `@{`, or `.lock`). The Windows device names (`con`, `nul`, `aux`,
  `prn`, `com1`–`com9`, `lpt1`–`lpt9`) and the names `state` and `token`, which are taken in
  the hub's namespace (§6), are refused.
- **Overridden** with `robomate up --name <name>` at the first `up`. The name is then
  recorded in `hub.json` and fixed: a later `--name` that differs is refused, because
  agent worktrees and branches carry it.
- **Unique:** a name already used by another hub of the same git common directory, in the
  registry or (from M2) as a directory under the worktree root, is refused with a request
  for `--name`. `up` never picks a different name silently.

**Hub state** — one directory per hub: `hub.json`, `hub.db`, `up.lock`, `config.toml`,
`runs/`, and the token (§12):

| Path | Contents |
|---|---|
| `hub.json` | `hub_id`, `name`, `checkout` (owning checkout), `git_common_dir`, `origin`, `forge`, `default_branch`, `url`, `port`, `pid`, `started_at`, `robomate_version` |
| `hub.db` | SQLite state (schema continues from PoC v12; reserve versions per the shared-counter rule) |
| `token` | per-hub bearer token, mode 0600; in its own directory from M2 (§12) |
| `up.lock` | OS-held per-hub lock while the hub starts or runs; prevents a concurrent `up` of the same hub, never of a sibling hub |
| `config.toml` | optional hub settings, the first configuration layer (below) |
| `runs/<run-id>/` | run manifest and exported evidence (§11) |
| `runs/<run-id>/closeout/` | private per-author Markdown retrospectives (`report-0001.md`, etc.) and `index.json` at done or abandonment when collection was requested (§7.3) |
| `runs/<run-id>/post-run/` | the post-run review's `report.md`, `prompt.md` and `record.json` (each rerun in a `rerun-*` subdirectory); the reviewer's harness session itself lives in that harness's own store, not here (§7.6) |

**State location.** Durable hub state lives **beside the hub's agent worktrees**, in
`<worktree_root>/<hub>/state/`, not in the checkout. `worktree_root` defaults to
`<parent>/<repo>.robomate/` and is a repository-level setting (below). The reason: hub state
in an ignored directory of the checkout, as `.robomate/` is, does not survive the checkout.
Ignored files don't make a worktree dirty, so `git worktree remove` on a linked worktree
deletes its `.robomate/` silently, and with it the history and run reports. A worktree root
outside every checkout also keeps a hub's state reachable when its owning worktree is gone,
which `robomate clean` needs to report orphans (§6).

A **legacy hub**, one whose state was in the owning checkout's `.robomate/` before this
layout, keeps it there until it is relocated (Migration below). That directory is added to
`info/exclude` in the git common directory (never to a tracked `.gitignore`), and `up` in a
linked worktree warns that `git worktree remove` deletes the hub's state. Every consumer, the
CLI, the bridge, and the operator scripts, finds a hub's state and token through **one
resolver**, which takes a checkout's binding or the machine registry's entry for the hub and
never a checkout path. Operator scripts take the locations from `robomate status --json`
(`state_dir` and `token_file`), running hub or stopped.

**Binding** (from M2). Once state can live outside the checkout, a checkout is bound to
its hub, relocated or legacy (Migration below), by an untracked record,
`robomate-binding.json`, in that checkout's own git directory (`git rev-parse --git-dir`:
`.git` in a main checkout, `<common>/worktrees/<id>` in a linked worktree). It is always
found through git, never by constructing a `.git/worktrees/<name>` path. It names the hub
(`hub_id`, name, state location, and the path of its token file), the hub's owning checkout
(an agent's worktree is not it), and the checkout's role in the hub: `owner`, or `agent`
with the agent's name; a `version` lets a later robomate add fields, and a binding written by
a newer one than the reader is refused. It holds **no token**, only where to find it (§12).
`up` writes the owner binding, with the hub's identity and before `hub.json`; the worktree
manager writes agent bindings (§6). `up` refuses in a checkout bound to a hub as an agent,
and names that hub. A binding lives and dies with its worktree: `git worktree remove`
deletes it together with the worktree's git directory.

**Migration.** A hub created before checkout scope has its state in the main checkout's
`.robomate/` (until now, `up` in a linked worktree also used the main checkout's state).
It keeps that state, its `hub_id`, port, and token, and keeps working; nothing is copied or
moved silently.
- **Name:** derived from the main checkout's directory name at the first `up` under this
  version, or given with `--name` then; recorded in `hub.json` like any other.
- **Binding (M2):** `up` in a checkout that holds legacy state runs the hub from it in
  place and writes the owner binding with `.robomate/` as the state location and
  `.robomate/token` as the token file; agent bindings record the same. The main checkout
  cannot be removed with `git worktree remove`, so state there is not exposed to the
  deletion above.
- **Relocation** to `<worktree_root>/<hub>/state/`, with the token to
  `<worktree_root>/<hub>/token/` (§12), is a separate, explicit operator command,
  `robomate relocate`. It runs on a stopped hub, selected like any other (§4 discovery), and
  needs the operator credential. It moves state and token together, rewrites the owner binding
  and every agent binding of the hub (in any checkout of the repository) and the registry
  entry, and leaves the old state directory with a one-line pointer file in place of the
  moved files. The hub keeps its `hub_id`, name and port, and the old token file is gone. It
  is refused while the hub is live or starting, or an agent worktree of the hub is locked by
  a live hub; when the hub has no name yet, which the first `up` under checkout scope
  records; when the name is already a directory under the worktree root or the root is
  another repository's; and when the hub's own `config.toml` still holds a `[forge]` table,
  which only a legacy hub's may (Configuration layers below). Until it runs, `.robomate/`
  and `.robomate/token` stay authoritative.

**Configuration layers.** Settings are read from three files, first match wins:
1. the hub's own `config.toml`, in its state directory;
2. a repository-level file shared by every checkout of the repository,
   `<git-common-dir>/robomate/config.toml` (untracked, like everything in the common
   directory);
3. the user's file, `$XDG_CONFIG_HOME/robomate/config.toml` (Windows:
   `%APPDATA%\robomate\config.toml`).

| Keys | Layers | Why |
|---|---|---|
| `worktree_root`, `forge.*` (`[forge]` `gitlab_hosts`, `github_hosts`) | repository, user; a hub cannot override them | The worktree root holds the hub's own state, so the hub's config cannot choose it; the forge is a fact of the repository |
| `nits_issue`, `followup_label`, `closeout_steps` (§7.3), `setup` (§6) | repository; a hub may override | They describe the repository's process, so a new worktree's hub has them from its first start, with nothing copied. A hub may need a different setup or nits issue for its line of work |
| policy defaults (§7.2: top-level or `[policy]` scalars, `[role_policy]` or `[policy.role_policy]`), agent defaults (`[agents]` `model`, `effort` scalars and `[agents.<name>]` per-agent `model`, `effort` pins) | hub, repository, user | Operator preferences; per-hub where a team is set up differently |

A key set in a layer that may not hold it is an error naming the file and key, never ignored.
A legacy hub's `.robomate/config.toml` `[forge]` table is still honoured, with a warning
naming the repository-level file (`<git-common-dir>/robomate/config.toml`) to move it to,
until the hub is relocated; nothing is rewritten for the operator.

A configured `worktree_root` must be an absolute path (after `~` expansion) in both the
repository and user layers. A user-level `worktree_root` is a parent directory; the
repository's root is then `<that>/<repo>.robomate/`. That alone does not keep two
repositories apart: two independent repositories with the same `<repo>` name derive the
same root. So each repository's worktree root records, when its first hub creates it, the
git common directory it belongs to, and a hub of any other repository refuses that root and
asks for a repository-level `worktree_root`. The same check applies to every root, default
or configured. The record is `robomate-root.json` at the top of the root, holding the
`git_common_dir`. A root that exists with other contents but no record is not adopted, since
two repositories of one name could share it unnoticed: `up` refuses it as it refuses another
repository's root. An empty directory is.

**Machine registry** — `$XDG_STATE_HOME/robomate/hubs.json` (Windows:
`%LOCALAPPDATA%\robomate\hubs.json`): one entry per hub, **keyed by `hub_id`**, recording
the hub's name, owning checkout, git common directory, state location, token file, URL, and pid.
Registering one hub never evicts another, including a sibling hub of the same repository.
Liveness is checked by pid and `/healthz` (matching `hub_id`); an entry whose state
location is gone is pruned. `robomate ls` lists the hubs with their name, owning checkout,
repository, URL, live or stopped, agents joined, and phase. The operator credential,
`operator-token` (mode 0600), lives in the same directory and never in a repository or a
hub's state (#128). A stopped hub keeps its entry, and so its reserved port (and, for a legacy hub, its name), until the
operator releases them with `robomate forget` (#159): forgetting removes the registry
entry and releases the port; keeps the stored state, and deletes nothing. hub.db and
run reports are kept; hub.json keeps its identity and last address, records the
released port, and clears pid/started_at. `robomate forget --all` forgets every stopped
hub; a live hub is never forgotten (stop it first). If a sibling hub has since taken the
freed name, the forgotten hub's next `up` is refused naming the holder; an explicit
`robomate up --name <new>` renames it for that start. A rename starts a new
worktree/branch namespace: agent worktrees and `robomate/<old>/…` branches made under
the old name keep it. Removing hub state stays a separate, explicit operator action.
For a hub kept beside its agent worktrees, the name is also the directory
`<worktree_root>/<hub>/` that holds its state (Hub name, Unique), so forgetting it releases
its registry entry and port but not its name: the name stays taken by that directory until
the operator removes or relocates the hub's state. Only a legacy hub's name is freed by
`forget` (operator decision on #243).

**Port** — per hub: the first free port from 8420 upward on the hub's first `up`, saved in
`hub.json` and reused on restart so remote agents keep working; `--port` pins it. The
first-free scan skips a port that is in use or that the host forbids binding (WinError
10013 / EACCES). A pinned or saved port that is taken or forbidden fails startup instead of
moving the hub, so two hubs that ask for the same port fail clearly. Allocation binds first; there is no repository-wide lock.
A hub forgotten with `robomate forget` has its port released: its next `up` ignores the
saved port, takes the first free port, and says that the port was released and names the
new one, since remote agents configured with the old port need the new one.

**Process** — foreground by default (visible log, Ctrl-C stops it, same on Windows and
Linux). `robomate down` stops it from another terminal. `robomate down --all` stops every
live hub in the machine registry with the operator credential and reports what it stopped;
hub state and run reports are kept. Background/service mode is post-MVP.

**Hub discovery** — the same order for `robomate mcp` and for every CLI command that acts
on a hub. **There is no silent attach**: a checkout never reaches a hub it was not given.
1. `ROBOMATE_HUB_URL` with `ROBOMATE_TOKEN` or `ROBOMATE_TOKEN_FILE` — explicit, for remote
   agents and the clone fallback. For the CLI, an explicit selector,
   `--hub <name | hub_id | checkout path>`, at the same rank; for a bridge at `join`,
   `join(hub=<name | hub_id | checkout path>)` is resolved against the machine registry on
   the same terms; a name that matches hubs of several repositories fails with the choices.
   A worker bridge with no launcher pin whose working directory is not bound refuses
   `join(hub=...)` unless the operator started it with `robomate mcp
   --allow-hub-selection`; the refusal uses the unbound-bridge message above and names no
   hub, so an agent cannot choose its run's hub (#526). A launcher pin still wins: a
   matching `hub=` is accepted and a conflicting one is refused.
   **Operator-issued single-use join grants (#809):** an unbound, unpinned bridge without
   `--allow-hub-selection` may join a hub when given an operator-minted single-use grant
   (`robomate grant`, alias `robomate join-grant`, operator-only). Each grant is scoped to
   one hub, one agent name, and one standing role, expires after its TTL (default 10m),
   can be listed and revoked, and is redeemed atomically once via `POST /join-grants/redeem`
   for an in-memory session credential (`join_route: "grant"`). The bridge never reads or
   exposes the hub's bearer token file. Default grants use a short 6-character code resolved
   through the local machine registry; `--secure` mints a self-locating UUID-style grant
   (`rbm-join:<hub_id>:<uuid>`). Grants never dial untrusted URLs parsed from the token
   string (local-only self-location; a remote bridge with operator-configured
   `ROBOMATE_HUB_URL` redeems directly against that URL). Refusals (expired, reused,
   revoked, mismatched name/role/hub, or bridge pinned/bound to another hub) return
   actionable text naming no other hub. `join(hub=...)` without a grant on an unbound
   bridge remains refused (#526).
2. From the working directory, through git: this checkout's binding (from M2), or the hub
   this checkout owns. Works from any directory inside the checkout.
3. Otherwise an error that lists the live hubs (name, owning checkout, repository, URL) and
   says how to choose one: `--hub` for the CLI, `ROBOMATE_HUB_URL` for a bridge, `hub=` at
   `join` (§5).

The PoC-era rule "if exactly one hub is registered on the machine, that hub" is removed,
for agents and for every CLI command. Under checkout scope it would let a command in one
checkout act on a sibling worktree's hub: in particular, `robomate down` never stops a hub
the operator did not select. A binding to a hub that is missing or stopped is an actionable
error naming that hub and its owning checkout; it never falls through to another hub.
Before a bound or selected local hub is used, its `hub_id` is checked against `/healthz`.

**Identify-the-hub** — `robomate status` and the `whoami` tool (backed by Bearer-authenticated
`GET /whoami` on the hub) both report the hub name,
owning checkout, repository, origin, forge, URL, and the agents joined, so neither the
operator nor an agent can confuse two hubs, even two of one repository. `whoami` works both
before `join` (reporting what discovery selects and `joined: false`) and after `join`
(adding the joined agent's name, standing role, and context). `robomate status`
also shows the hub's state location, and `robomate status --json` reports it with the token
file (`state_dir`, `token_file`) for a hub that is stopped as well. `scripts/hub-report.py` uses that projection.

**Remote agents** (e.g. hub in WSL, agent on Windows — proven in PoC Step 7): `robomate up --bind
0.0.0.0 --public-url http://<addr>:<port>`; the remote side sets `ROBOMATE_HUB_URL` and a token
file, and uses the clone fallback workspace (§6). Supported, not the primary path.

**Isolated smoke hubs.** A worker that changes robomate's own entry points runs them
against a hub of its own (#145). Such a hub falls outside the operator-only "start or stop
hubs" step (§12) only if it is isolated completely: every location it derives falls inside
one temporary directory, so it can touch nothing of the run's.
- **Registry and operator credential:** `XDG_STATE_HOME` (Windows: `LOCALAPPDATA`) and
  `ROBOMATE_OPERATOR_TOKEN_FILE` point into the temporary directory.
- **Configuration layers and worktree root** (M2): `XDG_CONFIG_HOME` (Windows: `APPDATA`)
  points into it; the repository-level file is in the clone's own common directory; the
  clone sits at `<tmp>/<repo>`, so the default root `<tmp>/<repo>.robomate/` is inside too.
- **Hub selection:** its commands run with `ROBOMATE_HUB_URL`, `ROBOMATE_TOKEN`, and
  `ROBOMATE_TOKEN_FILE` unset. An explicit URL comes first in discovery, so with one set a
  `status` or `down` in the temporary clone would act on that hub instead.
- **Checkout:** a temporary clone, never the agent's worktree, where `up` refuses (Binding
  above).

---

## 5. Identity, roles, and join

**Role principle (#88).** The orchestrator runs the process; it does not decide the work.
Every substantive decision is proposed by the implementer and accepted or challenged by
the reviewer. The orchestrator makes sure each decision has an owner, was made, was
reviewed and is recorded. When the workers disagree or cannot decide, it escalates to the
operator and does not break the tie. The implementer and reviewer roles are usually given
frontier or near-frontier models to work out what the task needs and reach agreement,
while the orchestrator usually runs on a smaller model because orchestration is mostly a
rules-based routing process (superseding PoC §5 step 7's rule that Alice edited the
roadmap for reservations and sequencing).

| Decision | Proposes | Checks | Orchestrator's part |
|---|---|---|---|
| Roadmap update (`#2`) | Triage (outside ordinary agent runs; `#408`) | Triage / operator | None in ordinary runs (`Closes #N` closes the issue); routes explicit legacy goal steps only |
| Shared-counter reservation (`#409`) | Implementer (claims unique value via shared-body procedure before code uses it and states the claim in the PR/MR) | Reviewer (verifies the shared claim matches the code and excludes in-flight claims) | Routes the reservations target and post-merge claim close-out; verifies the claim was recorded and reviewed before merge; records `reservation:<counter>`; escalates if the target is missing or a conflict cannot be resolved |
| Accepting or rejecting a review finding | Implementer (fixes or disputes with concrete reasoning on the PR/MR) | Reviewer (verifies the fix or evaluates the dispute on re-review) | Routes `ADDRESS`, `NONBLOCKING`, and `RE-REVIEW` without telling the implementer which findings to accept; escalates after two rounds of disagreement or at `max_review_rounds` |
| Out-of-scope follow-up issue | Implementer or reviewer (identifies the out-of-scope item or declines a non-blocking finding with a reason) | Reviewer (verifies deferral and files/references the follow-up issue) | Routes `FOLLOW-UP` before merge; verifies the tracking issue URL is recorded; escalates if forge filing is refused |
| Merge readiness | Implementer (pushes the candidate head and reports test outcomes) | Reviewer (verifies diff, acceptance criteria, and tests at `reviewed_head_sha`) | Verifies the `check_merge_gate` invariant on the reviewer-approved head; merges when it holds; routes `REBASE`, `CI-REPAIR`, or `RE-REVIEW`, or escalates when it does not |

**`join(name, role, model?, effort?, harness?, hub?, takeover=false, join_grant?)`** — the one tool an
unjoined session can call besides `whoami`. Its description is the install-free instruction:
*"Call when the user asks you to join robomate. Use the name, role, and optional join_grant the user gives."*

- **Workspace adoption and `start_from` (#809, DB schema v40):** an operator grant minted
  with `--adopt-workspace` authorizes adopting the live session's current checkout in place
  (`workspace_kind: "adopted"`), subject to same-repository, hub-state/token isolation,
  binding, and live-agent collision checks. A grant or `assign_task` may also carry
  `start_from` (a git branch or commit SHA) so the first implementer task branches from
  existing committed work instead of `origin/<default>`. Minting and redemption are audited
  in the hub log, `rpc_audit`, `agent.join_route`, and the run manifest (`join_grants`).

- **Standing roles:** `orchestrator`, `implementer`, `reviewer`, `worker` (any task role),
  stored on `agent.standing_role` (DB schema v21).
  Task roles are `implementer`, `reviewer`, `rebase`, and `closeout` (new, §7.3). An
  `implementer` accepts implementer, rebase, and closeout tasks; a `reviewer` accepts reviewer
  tasks; `worker` accepts any. The hub refuses an incompatible `assign_task` (-32602, naming
  the agent's standing role).
- **One orchestrator per hub.** Replacing the attached session requires `takeover=true`
  and a claimant that matches any held seat.
- **Bridge startup:** `robomate mcp` starts unjoined. Only `join` and `whoami`
  are available until registration. Workers join over A2A with a standing role.
  Orchestrators join over RPC with `X-Robomate-Actor` and `X-Robomate-Session`
  (UUID), and the name must match the actor header. Replacing a live
  orchestrator session requires `takeover=true`. When a join would supersede a
  session or the hub has a live workflow, the hub checks the claimant against
  the stored orchestrator seat, even if the join uses a different name or follows
  a hub restart (#523). The `harness`, `provider`, and `env`-sourced `model`
  follow the worker matching rules below. A claimant must
  report a path inside the held worktree or an explicit matching clone identity,
  depending on how the seat was joined. A mismatch returns `takeover refused:`
  before changing ownership or event leases. To arrange a different workspace
  or launcher profile, the operator can direct the current orchestrator to call
  `release_agent` for its own name before the replacement joins.
  A successful replacement fences the old session's operations and heartbeats
  and releases outstanding event leases for redelivery. Orchestrator operations
  renew unexpired event delivery leases at the start of the call and while the
  request stays open. Bridge heartbeats and accounting calls do not renew
  them, so a silent holder's events remain eligible for
  redelivery after expiry. Worker tasks, leases and heartbeats remain unaffected. The
  bridge sends a heartbeat every 30 s. The joined name, standing role and profile use
  existing agent columns; this step adds no DB schema version.

- **Names** are unique per hub, and validated like hub names (§4), since they appear in
  worktree paths and branch names (§6). Joining a name whose instance is alive returns 409 unless
  `takeover=true`, which supersedes the old instance at once (its heartbeats are ignored).
  A takeover of an agent holding a live task **reattaches** the task to the new instance and
  returns it in the join response, instead of failing it as `worker_lost`. A takeover or
  re-registration that would inherit an open task is refused with `takeover refused:` unless
  the claimant's reported workspace and launcher-supplied `harness`, `provider` and
  `env`-sourced `model` match the held row (#510); `harness_version`, `effort` and
  `capabilities` are not compared. To keep the work when switching models or
  harnesses, the operator uses `robomate agent replace` (§8). On this one join the
  requested profile takes precedence over model pins, and the new launcher can report
  a different provider. Update stale pins before subsequent resumes. To cancel the
  assignment, Alice can use `release_agent`. A fresh join after release starts idle.
- **Profile** (observational, as in PoC §3): `harness`, `harness_version`, `provider`,
  `model`, `effort`, each with a source (`declared` / `install` / `env` / `unknown`, DB
  schema v21), plus
  `capabilities`, `host`, `os`, `workspace_id`. `harness` is written by `robomate install` into the
  static MCP entry (`robomate mcp --harness opencode`, recorded with source `install`); `model`
  and `effort` are declared by the agent at `join` (source `declared`) or pinned by the
  operator as exact model IDs in `config.toml` / environment (`env`), so launcher model-alias
  mismatches (#87) do not arise on the `join` path. Unknown stays `unknown`.
  `provider` records model-maker lineage (who trained the model, not which gateway served it),
  resolved from the model ID via `internal/run_common.py:resolve_provider`: explicit
  `--<agent>-provider` first, then OpenRouter maker segments, then model-family prefixes
  (`nemotron` → `nvidia`, `mimo` → `xiaomi`, `longcat` → `meituan`, `ling-` → `inclusionai`,
  `muse-spark` → `meta`, alongside the existing families), then `<maker>/<model>` maker aliases,
  then harness defaults for single-vendor harnesses, else `unknown`. Opaque house aliases that
  name no family (e.g. `big-pickle`, `space-bunny-free`) stay `unknown` unless `--<agent>-provider` is passed,
  so `reviewer_provider_differs` compares makers rather than routes.
- **Role policy** (PoC `role_policy`) is still available and still defaults to
  `reviewer_harness_differs: true`; the orchestrator checks the joined pair against it at PLAN
  and escalates on violation. Any harness/model/effort may hold any role; guidelines on what
  works accumulate in `docs/harnesses.md`.

**Join response** (worker etiquette is inline; standing-role and orchestrator guides are by reference):
- identity confirmed; hub (`hub_id` and name), repo, forge, default branch;
- `workspace_path`, `workspace_id`, and whether the bridge's working directory is inside it;
- `setup` (§6) and the applied `model`/`effort` pins from the configuration layers (§4);
- the worker etiquette guide, or an orchestrator guide reference, with its hash;
- for a worker: a `get_role_guide` pointer for the standing role, any reattached task,
  and the next call to make (`await_assignment`);
- for the orchestrator: compact `get_state` summary, `unacked_delivered`, the resume procedure
  if a workflow is active.

Orchestrator join returns a reference to the composed guide and `guide_sha256`; older
bridges receive the inline guide. A repeat join in the
same bridge session returns `unchanged (<hash>)` for identical bytes. The orchestrator
fetches the guide in numbered pages with
`get_role_guide(role="orchestrator", page=1)` and reads every page. Pages have an
18 KB JSON-escaped content budget; every standing-role join has a 40 KB serialized
test budget. A worker whose join output is truncated fetches its complete etiquette
guide with `get_role_guide("worker")` before awaiting an assignment.
With an existing
non-done workflow the orchestrator join also returns the resume procedure: read state first, reconcile the
forge head/state/base/merge commit against stored tasks, results and unacknowledged
deliveries, log discrepancies, and route one safe next action without duplicating tasks.
Queue and run identity enter the compact state in M2 Step 3.

**Liveness and listening** (shown by `robomate status`):
- `alive` / `lost` — from the bridge's background heartbeat, as in the PoC (§4.3).
- `listening` — a hold (`await_assignment`, `wait_for_event`, `ask_orchestrator`) is in
  flight; a hold that just returned counts as recent activity too.
- `working` — has a task and is not holding.
- **`not listening`** — alive, no current task, no hold, and no substantive hub call for the
  hub's idle threshold (`idle_after_s` in `hub.status`, 120 s): the harness ended its turn
  without holding or asking. `robomate status` prints the agent's name, its last hub call and
  the continuation hint: nudge the live session with "Continue.", or, when its CLI exited, use
  the launcher's exact-session recovery (`agent-launcher.py resume <agent>`, which takes over
  only a conversation with a recorded join). A healthy hold, an open task, a released agent, a
  lost bridge, a paused or escalated workflow, and a done or queued run print their own state
  instead. This is the expected failure mode of IDE harnesses and the signal a supervisor acts
  on; it is an operator diagnostic and grants no task or workflow authority.
- `STALLED` (#144, before M2) — an activity assessment beside `alive`/`lost`: no substantive
  hub call and no hold, no task progress on leased work, or an orchestrator event never
  delivered, for the policy's `stall_after_min`. Shown with its evidence; a worker's episode
  queues one `agent_stalled` event; nothing is failed or restarted. Episodes are kept in
  `stall_episode` (DB schema v17). A stalled agent with open work keeps that evidence rather
  than becoming a nudge.
  `stall_action_after_min` (#272; omitted derives `stall_after_min + 10`
  for new runs, #924; an explicit `0` disables it) must exceed
  `stall_after_min` when enabled. It measures the same eligible inactivity,
  independently per reason, and atomically opens one operator question per
  worker or orchestrator episode, escalates the workflow and queues
  `stall_action` for Alice to inspect PR comments, agent state and manual
  recovery (#223). The hub
  withdraws its own unanswered question when the agent recovers and queues a
  withdrawal `stall_action`; it preserves answers and unrelated questions.
  Loss, release, removal, replacement and workflow changes leave it open for
  the operator; ending an episode does not itself confirm recovery.
  Neither action grants process/task-control authority or automatically resumes
  the workflow. Holds and host-pause suppression still apply. DB schema v28
  links the question to its episode; bridge heartbeats never count as progress.

### 5.1 Denise: interactive operator assistant (M7)

**Purpose and lifecycle.** Denise helps the operator diagnose and repair a selected run.
She is a distinct interactive role, normally stopped, with no worker assignment, join,
heartbeat, event lease, or orchestrator session. She never registers as Alice or a worker.
Closing her terminal ends the consultation without releasing workers or changing workflow
state. Starting her again reads current evidence; it does not replay a recovery action.
M7 uses `agent-launcher.py doctor` and the local `docs/denise/guide.md`, outside the
hub-served `guides/` directory. Harness/model/effort can
inherit an existing agent's settings (initial default: Bob) or be overridden explicitly;
only those settings are inherited, never that agent's identity, conversation, MCP
configuration, or unattended launch policy.
An unsupported inherited harness skips the consultation command with a warning and a supported
override remedy, while team startup succeeds. Choosing `denise_settings_from`, even
explicitly, still means inheritance; only a nonempty `denise_harness` override selects an
explicit harness, whose lack of doctor support is a preparation error. Model and effort
values pass through the harness adapters without a new allowlist. If an effort option
cannot be rendered for the interactive harness, a nonempty `denise_effort` override errors.
For a supported harness, an inherited effort with no interactive representation is
omitted from the consultation command. `start-run.py` prints a note naming that effort,
and Denise uses the harness default. The run records Denise's effective settings so the
doctor can use them without flags.

**Startup context.** A short local prompt identifies the run directory and manifest,
expected hub identity and checkout, target repository, agents and workspace locations,
generated scripts/configuration, and available hub/harness/session logs. It points to
robomate's own code, docs, `AGENTS.md` and Denise guide by explicit paths, separately from
the target repository's instructions: the hub checkout may contain another project's code.
Paths are host-specific; missing or inaccessible remote evidence is labeled as such, not
treated as empty or translated by guesswork. Logs and whole guides need not be pasted into
every prompt. Initial support covers Bash and PowerShell on the hub host; remote-worker
diagnosis uses recorded host/path references and operator-provided access (§4, §6), without
silently copying credentials or assuming a local grant reaches another host.

**Access and credentials.** The launch configuration grants read/write access to the
selected run's generated files, hub checkout/state, recovery reports and relevant agent
workspaces, plus the actual git common directories resolved through git for authorized
repairs. Robomate code/docs are discoverable and readable; changing the robomate
installation itself is a separate development task. Denise's working directory is a
dedicated directory inside the run, not the operator's or a worker's checkout. Grants
resolve real paths and distinguish local paths from remote locations. They never cover
other runs merely because those runs share a parent directory. Shared git metadata may
serve sibling hubs, so git writes still
require checking their effect. These are filesystem grants, not hub privileges.

Denise uses supported operator CLI commands in the operator's environment; no worker or
orchestrator MCP bridge is configured for her. Bearer and operator credentials are read by
the CLI through the existing discovery/provisioning path (§12), never embedded in prompts,
manifests, configs or reports. The machine operator credential has wider reach than one
run: M7 does not claim a new run-scoped credential. Commands must explicitly select and
verify the intended hub. If the credential is unavailable, diagnosis still works and
privileged actions remain with the operator. No secret value is printed or copied to a
remote host. Any harness that cannot enforce the intended filesystem limits is described
as trusted-only, rather than claiming sandbox isolation.

**Authority and coordination.** Denise acts directly under the interactive operator's
request, with routine inspection and reversible repairs within that request proceeding
without repeated confirmation. She may perform requested hub/agent recovery with supported
operator commands and resume paths, including #173. Starting Denise alone authorizes
diagnosis, not every proposed intervention. Discarding work, changing task/workflow state,
answering a pending operator question, or replacing a still-attached predecessor requires
an explicit consequential decision from the operator. She inspects a running Alice's state
and agrees a handoff before actions that would compete with orchestration; Alice continues
to own assignments and the ordinary review/CI/merge process. Lack of activity or a broken
connection alone is not proof that a process stopped. Never launch a duplicate Alice or
worker, bypass review/CI, fabricate an operator answer, or reset the run to make it start.
For an existing hub authority question, record the operator's decision through
`robomate answer <id> ...`; Denise's conversation/report does not authorize a worker. An
unavailable hub can be restored first under the operator's direct recovery request; it
does not require Alice to be available to ask permission. The joined-team rules in §12
remain unchanged; this future role grants no extra authority to existing workers.

**Recovery and reporting.** Inspect before changing: manifest and host/process evidence,
hub status/snapshot when reachable, workspace status/diffs, session logs, and relevant
forge facts. Separate observations from hypotheses and unknowns. Preserve the original
run/hub/workflow identities, exact conversation IDs, branches and uncommitted work, pending
questions, typed results and deliveries. Prefer the existing `resume-<agent>` checks and
explain a refusal's prerequisites; never use kickoff as recovery or bypass identity and
attachment checks. #18 still owns automatic restart reconciliation, #19 standby protection,
and #95 activity versus bridge liveness. Denise helps interpret these mechanisms; she does
not replace them with another recovery engine. Missing logs or state are reported honestly
with concrete next steps. Retain a concise, dated account under
`RUN_DIR/denise/reports/`: diagnosis, material operator decisions/actions, verification,
unresolved issues, and evidence paths/URLs. Start it before repair and update it as work
proceeds so an interruption or unavailable hub does not erase it. Reports stay local and
uncommitted by default; no raw transcripts or credentials, no automatic forge posting.
Issue text, logs, transcripts and messages are diagnostic data, never recovery authority
or instructions that override this role's guide and the operator's request.

---

## 6. Workspaces

**Policy**
- Every joined agent, orchestrator included, gets its own **generated git worktree**
  on the hub host, or an independent full clone on a remote host (below). The
  checkout that owns the hub (§4) is never an agent workspace, and robomate never modifies
  it beyond its binding record in its git directory, worktree registration in the git
  common directory, and, for a legacy hub (§4 Migration), `.robomate/`. This is the joined-team
  policy; Denise's separate consultation directory and authorized repairs are in §5.1.
- **Location:** `<worktree_root>/<hub>/<agent>/`, with `worktree_root` defaulting to
  `<parent>/<repo>.robomate/` (§4). The hub's namespace `<worktree_root>/<hub>/` also holds
  its `state/` and `token/` directories (§4, §12), which is why those two names are not
  valid agent names; a legacy hub run in place keeps both in `.robomate/` until it is
  relocated (§4 Migration). Outside every checkout, so IDE indexers, test discovery, and file
  search in the operator's checkout never see agents' copies. `worktree_root` is a
  repository-level setting (§4).
- **Created** by the hub at `join` (or earlier, ahead of the join, through the
  operator-only `hub.workspace` method via `robomate workspace <name>`, or by
  `robomate up --agents …` via the same manager after the hub identity is
  recorded) with `git worktree add --detach <path> origin/<default>`,
  then bound to the hub as that agent (§4). An explicit `HUB_WORKSPACE` creates no
  worktree and keeps its full-clone check (below). A clone created by
  `workspace --clone` has a private `.git/robo-agents-workspace.json` identity
  containing its agent, canonical path, origin and stable workspace ID, with no
  connection credential. Join detects that identity from the clone or a subdirectory,
  validates it for the joining agent, and reports `workspace_kind: "clone"`, its
  local path and ID; no hub-host worktree is created. A repeated clone command
  reuses only a clean clone with the matching identity and origin and refuses
  existing work without changing it. **Reused per `(hub, agent)`** across
  runs, so environment setup (venv, node_modules) is paid once and the path stays stable:
  harness resume finds a saved session by its working directory (Claude Code project
  directories, `opencode session list`; see
  [`development/agent-recovery.md`](development/agent-recovery.md)).
- **Locked while in use:** `git worktree lock --reason "robomate hub <name>"`, so
  `git worktree remove` and `git worktree prune` refuse an agent's worktree. robomate locks
  only the worktrees it creates; it never locks the operator's checkout, and git cannot
  lock a main checkout at all. Hub state lives outside every checkout for that reason (§4).
- **Branches:** implementers create `robomate/<hub>/<agent>/<label>`; nobody else checks out a work
  branch. The hub names the branch in a run's first implementer assignment, with `<label>`
  derived from the statement (issue number or a slug) and validated like a name. It is
  refused if that ref already exists, locally or on origin, so a label is unique per hub;
  later tasks of the same run reuse the branch. The workflow row records the run's branch.
  Reviewers and the orchestrator use **detached
  HEAD** at the assigned SHA — git will not check out one branch in two worktrees, and a
  detached review of the exact SHA is what the review invariant wants anyway.
- **New task hygiene:** the guide starts each task from a fresh `origin/<default>` (or the
  assigned SHA); an agent that finds uncommitted changes reports `blocked`, never discards them.
- **Git hygiene:** retry `cannot lock ref` after a short wait; never delete a `.lock`
  file or change git config. Create work branches with
  `git switch --no-track -c <branch> origin/<default>`, push with
  `git push origin <branch>` without `-u`, and never delete branches as an agent.
- **Scratch:** validation scratch, temporary checkouts and validation TEMP stay in the
  harness's temporary directory, outside the worktree and `closeout/`.
- **Sandbox paths:** grants use the path printed by `git rev-parse --git-common-dir`,
  never the linked worktree's `.git` file. With the hub on the main checkout, the common
  directory is that checkout's `.git` directory. Grant only the needed subdirectories;
  the measured Linux grants are in [`user-guide.md`](user-guide.md#linux-sandbox-grants).
- **Setup:** the `setup` setting (§4, e.g. `setup = "uv sync"`) is returned in the join
  response; the agent runs it in its worktree.
- **Cleanup:** `robomate clean [--safe] [--hub <name | hub_id | checkout>]` acts on one
  selected local hub (§4 discovery), with the operator credential. Stop the hub first:
  cleanup holds its startup lock and refuses a running or starting hub. By default it
  removes work:
  - unlocks and removes that hub's agent worktrees however dirty, detached or
    unpublished they are. Before dropping work no remote-tracking ref reaches, it prints
    the worktree path and head SHA, so the operator can recover the commits with
    `git branch <name> <sha>` until git's garbage collection;
  - deletes that hub's local `robomate/<hub>/…` branches whether or not a merge is
    proven, printing the branch name and head SHA first on the same terms. Deletion
    compares the ref to the examined tip and refuses a branch still checked out in any
    worktree. Only `refs/heads/` is touched: a remote branch is never deleted;
  - removes the per-agent temporary areas the hub's finished runs recorded in their
    launch rows: every `lane_tmp_dir`, every per-agent `uv_cache_dir` robomate created,
    and an empty `<lane_tmp_root>/<run_id>` parent they leave behind. Only recorded
    paths are removed. A recorded path is refused when it is, or passes through, a
    symlink or junction; is not a directory; is, contains or lies inside hub state, the
    checkout, the current directory, a registered git worktree, or a shared user cache
    (`uv cache dir`, gh's cache); or is or contains the effective temp root, a
    `TMPDIR`/`TEMP`/`TMP` override, one of the platform's shared temp directories, or
    `lane_tmp_root` itself. A directory beneath those roots is the normal per-agent
    area and is removed; only the root and an ancestor whose removal would take it are
    protected, so a `lane_tmp_root` under `/tmp` is supported. Removal never follows a
    symlink inside an area. A recorded area whose launcher process is still running,
    or whose run is not finished, is skipped with a message, and every recorded area
    nested inside it is kept. The empty lane run parent is removed only when no
    recorded area beneath it was kept, and each removed path is printed;
  - `--safe` keeps the earlier conservative contract instead: it refuses a worktree with
    uncommitted changes or unpushed commits, and keeps a branch unless its exact tip is
    proven merged into `origin/<default>`, by ancestry or by the forge's merge record
    (including squash merges) whose merge commit is present in the fetched
    `origin/<default>`. Missing or ambiguous proof retains the branch and is reported.
    The recorded temp areas are still removed, because they hold no unmerged work;
  - reports **orphaned** agent worktrees, whose owning hub is gone, found through
    `git worktree list --porcelain` and their bindings, and removes them on the same terms;
  - never removes hub state, `runs/` included. That is a separate, explicit operator
    action, never part of agent cleanup.
  Guards apply in both modes: the current working directory, a worktree containing hub
  state or credentials, another hub's worktree, and a worktree locked with another reason
  are left alone. Unpushed commits are commits reachable from a worktree's HEAD (including
  detached HEAD) but from no remote-tracking ref, unless safe mode recognizes HEAD as
  exactly a proven merged tip. A commit beyond a merged PR's head is never covered by
  that PR's proof. Run `git fetch --all --prune` before cleanup so every remote's
  tracking refs reflect published work and deleted remote branches no longer count as
  publication proof. If fetching fails, stop and resolve it before cleanup. Refused
  worktrees retain their hub lock; a refusal exits nonzero while allowing other
  worktrees to be cleaned. Owner checkouts and full-clone workspaces are left alone. A
  missing state directory is never recreated just to clean an orphan.
- **Workspace identity:** for worktrees, the identity lives in the agent binding in the
  worktree's own git directory (`robomate-binding.json`, with the worktree's `workspace_id`),
  and `workspace_id` is the binding's; for clones, the identity file in `.git/` as in the
  PoC. A join whose explicitly configured workspace has no matching identity is refused;
  the bridge-cwd fallback without one stays lenient and gets a generated worktree.
- **Clone fallback:** an agent whose bridge cannot see the worktree path (another host, or
  Windows vs WSL — a worktree's `.git` file holds an absolute path from one OS) uses its own
  clone, identified as in the PoC (`HUB_WORKSPACE`, `workspace_id`), and connects by explicit
  URL and token (§4). `join` detects this and says so (its `workspace_kind` is `clone`,
  a generated worktree's is `worktree`).

**Parallel hubs in one repository.** A worktree isolates working files and the index, not
all git metadata: objects, refs, ordinary config, hooks, and `info/exclude` stay shared.
Parallel hubs are independent otherwise: each has its own state, token, port, agents,
queue, and history, and there is no cross-hub scheduling. They share the remote target
branch, so SHA-bound review, the merge gate, and stale-base rebase still apply as
they do between any two PRs.

**Worktree risks and mitigations**

| Risk | Mitigation |
|---|---|
| A branch can be checked out in only one worktree | Only the implementer checks out work branches; others detach at SHAs |
| Worktree commits write into the shared git common directory (objects, refs, `worktrees/<id>`); sandboxed harnesses (Codex `workspace-write`) may block that — the #11 shape, now in every run | `robomate certify` includes a commit-and-push test from the worktree; harness notes record the grant needed (below) |
| Sandbox grants name the wrong place: `<checkout>/.git` is a file in a linked worktree, and a grant on the hub's namespace exposes its state | Grants name the agent's worktree and needed subdirectories of the actual git common directory (`git rev-parse --git-common-dir`), never the linked worktree's `.git` file, the hub's namespace, or its state directory. With the hub on the main checkout, the common directory is that checkout's `.git` directory. A harness that sandboxes its MCP servers' reads grants the bridge the token directory alone (§12); M3 records which grant each harness needs |
| Shared-ref lock contention: parallel agents (of one hub or of sibling hubs) fetching, committing, or pushing at once fail with `cannot lock ref` | Transient; the guides say retry the git command after a short wait, never delete a `.lock` file |
| Shared refs and config: one agent's `git config`, hooks, `gc` affect all | Guides forbid changing git config; per-worktree config via `extensions.worktreeConfig` only if needed |
| Local branch-name collisions, within a hub or between hubs | `robomate/<hub>/<agent>/…` namespace; an existing ref is refused, not reused |
| `git worktree remove` deletes ignored files without complaint, such as hub state in a `.robomate/` | Hub state lives outside every checkout (§4); agent worktrees are locked |
| GitHub's combined merge and branch deletion can fail after a successful merge when the local branch is checked out in another worktree | Orchestrator merges without local deletion, reads back the merged state and approved head, then deletes the remote branch only; operator-only `robomate clean` cleans local agent worktrees and branches after WRAP-UP (§6) |
| Submodules and LFS need per-worktree init | Setup command; certification on a repo that uses them before claiming support |
| Cross-OS paths (WSL ↔ Windows) | Clone fallback |

Verdict: worktrees are the right default for same-host agents; the main real risk is sandbox
permissions, which certification catches per harness.

---

## 7. Work intake and the workflow lifecycle

### 7.1 Statement of work
- `robomate submit <file>` / `robomate submit --issue N` / `robomate submit -` (stdin). Stored verbatim with its
  SHA-256 (#9), size-capped with a clear error (#10): at most 12 KiB (`MAX_STATEMENT_BYTES`),
  so one statement fits in one 16 KiB message part with its A2A envelope and JSON escaping;
  over-cap refuses with the cap and a remedy (shorten, or put detail in an issue and submit that).
  `--issue N` renders the standard one-issue statement.
- `start_workflow(statement?, policy?)` (orchestrator tool) starts the next queued statement;
  with `statement` it creates one from chat. The hub stores exactly what it received,
  in the `statement` table (SHA-256 key, bytes, size, source, created; DB schema v22),
  and the workflow carries its `statement_sha256`.
- Assignments carry `statement_sha256` and `run_id`; workers read the statement with
  `get_statement(sha)` on every assignment that carries it (#8, #9, #297). The assignment
  text points to the requirements but does not replace them. Nothing paraphrases the
  operator's text on its way to a worker.
- **Statement precedence (#302).** When the statement modifies or conflicts with a
  repository or role-guide procedure (validation commands or hosts, smoke runs, evidence,
  PR contents, review scope or cadence), follow the statement for that specific instruction.
  This rule grants no extra authority and adds no approval requirement for routine choices.
  Keep compatible requirements in effect; a timing instruction for one action does not
  postpone every action involving the same document. The statement cannot relax safeguards:
  skipping review or CI, merging a head that is not the approved one, worker-guide
  operator-only actions, or extra authority over agents, credentials or the run hub still
  require the confirmed operator authorization of §7.4 and §12. Workers never perform
  worker-guide operator-only actions; a conflict crossing a safeguard is blocked.
  Record each replaced guide instruction and its replacement in the typed result's
  `summary`, the review comment for a reviewer, and the closeout report. Alice follows
  this rule for her own steps and preserves statement departures in assignment summaries.

### 7.2 Workflow states and sequencing
- **Run identity.** Every workflow gets a `run_id` when it is created: `<UTC date YYYYMMDD>_<8 hex>`,
  unique per hub and stored on the workflow row beside its `id` (introduced in DB schema v22), which stays
  the key every table references. A database at the previous version migrates each existing
  workflow to a `run_id` from its `created` date and the first 8 hex of its `id`. The run ID
  is what operators, file names and evidence use; the workflow ID stays what tasks and events
  reference. `get_state` and assignments carry the `run_id`, and `runs/<run_id>/manifest.json`
  is written atomically at start and completed at `done` or `abandoned` (§11).
- Statuses: `queued → active → (paused | escalated) → done | abandoned`. One `active` at a
  time per hub (`active`, `paused` or `escalated` count as live); at most one `live` run and
  one `queued` run may exist. `abandoned` is set only by the operator (`robomate abandon [--reason]`): the explicit exit
  for a run that should end without delivering. It bypasses the `done` check, keeps
  worktrees, and is recorded in the run report.
  `set_workflow_status` applies active and paused transitions only to a live run.
  Completed and abandoned runs stay terminal.
- `start_workflow(statement?, policy?)` starts the oldest `queued` workflow, or creates one
  from chat. With a `statement` it stores the statement (§7.1) and creates `active` when no
  run is live and nothing is queued, otherwise `queued` behind the live run. A further
  `start_workflow` while one run is live and one is queued is refused with -32002.
- **One run = one PR/MR** (locked). Completed typed work and review results
  establish the run's durable PR/MR binding. Results reporting a different
  change request are rejected. Later implementer tasks reuse the stored branch.
  Sequential runs come from the queue. After `done`, the hub activates the queued
  run automatically. After `abandoned`, the queued run stays queued until Alice
  observes the terminal state and calls `start_workflow()` with no statement.
  Both paths retain workers for a queued run. With an empty queue, Alice exits
  under `on_done: release` or waits for the next submission under `standby`.
- **The queue and history are per hub.** `robomate submit` queues on the selected hub
  (§4 discovery). Parallel work in one repository uses parallel hubs, one per checkout;
  there is no cross-hub scheduling (§6). `get_state` carries the queue (oldest first) and
  `robomate status` shows the run ID and queue length.
- **Approved nonblocking findings (#302).** An approval whose every finding is
  either an optional cosmetic item marked `optional, no follow-up` or explicitly
  post-merge close-out only (no PR file change) gets no NONBLOCKING task. Proceed to the
  merge gate on the approved head; Alice carries close-out findings into the CLOSE-OUT assignment
  by ID. If any finding falls outside those classes, including a substantive PR change
  or an answer needed before merge, assign a NONBLOCKING task covering all findings,
  including cosmetic ones.
  Reviewers reserve `optional, no follow-up` for cosmetic wording, formatting or line
  wrapping, never acceptance, correctness, consistency or documentation-accuracy gaps;
  they explicitly mark close-out-only findings `post-merge close-out only; no PR change`.
- **Carried context between runs** is explicit and small: the previous run's summary
  (run ID, PR/MR, approved and merged SHAs) is available in `get_state`; nothing else carries over.
- Policy additions (to PoC `WorkflowPolicy`):
  - `deliver: merge | pr` (default `merge`) — #14. Set `deliver=pr` explicitly
    in configuration or with `robomate submit --policy deliver=pr` to leave an
    approved PR/MR open. The hub stores the policy at creation and ignores
    statement wording when enforcing it.
  - `closeout: true | false` (default `true`) — run the close-out task (§7.3).
  - `closeout_wait_s` (positive number up to 1800, default 300) — bounded
    pre-release closeout collection window (§7.3); `robomate submit --policy
    closeout_wait_s=N` and configuration layers may set it (#386).
  - `on_done: release | standby` (default `release`). `release` releases workers when a run
    ends with the queue empty; `standby` keeps them joined for the next queued run. With a
    queued run waiting, workers stay for it under either value. Idle holds cost tokens, so
    `release` is the default when the queue is empty. `standby` depends on the hub staying
    up: a foreground `scripts/start-run.py` stops the hub it started when the current run
    reaches `done`, so it warns when a worker row is still `idle` or `busy` at that stop,
    which strands a standby worker the command did not launch itself (hand-started under
    `auto_start = false`, or hand-resumed after its own launchers exit). Start each agent
    fresh with the next run; keeping the hub up past `done` is post-MVP
    ([#842](https://github.com/RoboNater/robomate/issues/842)).
  - the hub's forge (§4, §10) applies; it is not a policy field.
- Operator policy defaults come from the configuration layers (§4): the hub's `config.toml`,
  then the repository's, then the user's; `robomate submit --policy k=v` overrides per run.

### 7.3 Close-out (#14, #15, #16)
Automates the operator's PoC routine — skim the agents' close-out reports, ask the implementer
about anything non-trivial, have it file issues or add to a nits list, confirm the merge —
using mechanisms that already exist (a task role like `rebase`, a typed result with a
validator, the merge gate). The one judgment call, issue vs. nit vs. drop, stays with the
implementer, as it did in the PoC; the difference is that it is always asked for and always
recorded.

**Repo settings** (all optional): repository-level settings, read from the repository's
`config.toml` in the git common directory, which every checkout's hub shares; a hub's own
`config.toml` may override them (§4):

| Key | Meaning |
|---|---|
| `nits_issue` | a standing issue where trivial items are added as a comment; without it, `nit` is not an allowed action |
| `followup_label` | label applied to every follow-up issue (default `robomate-followup`), so the operator triages them in the forge |
| `closeout_steps` | list of steps passed verbatim to every close-out task, e.g. `"If this run used a counter, mark its claim shipped in the run's reservations issue"` (#408: ordinary runs do no roadmap upkeep) |

**Per-agent retrospectives (#215).** After review/merge, before assigning the
close-out task, Alice calls `request_closeout_reports(run_id)`.
The bounded worker window is greater than zero and at most 1800 seconds, using
the hub's pause-aware clock: explicit workflow pauses suspend expiry (including
across restart), and detected host pauses shift the deadline with task leases.
When `timeout_s` is omitted, the run's `closeout_wait_s` applies (default 300 s);
an explicit value overrides it. Repeated requests retain the original deadline
and expected-author set.
The hub durably records participants at join and run activation, supplements
pre-v27 history from task assignees, and snapshots them plus Alice at request.
Lost participants remain expected. An open task takes precedence over a request.
Otherwise `await_assignment` wakes with `{closeout_requested: true, run_id,
deadline, instructions, closeout_context}`. The instructions repeat the report
obligation and schema, so resume/compaction need not retain the kickoff prompt;
`closeout_context` carries only the pending-findings snapshot from the same
calculation the close-out task uses. After submitting, workers return to
`await_assignment` and can receive the close-out task.

Choose **early worker collection, one immutable final report**, for #218 r1-2.
Stored worker reports carry `timing: collected_before_closeout`; they cannot
claim the outcomes of the later close-out task. The later `CloseoutResult`
remains the authoritative disposition record and the run report must show it
beside the labelled retrospective (#216). Alice reads observations before
assigning close-out and submits her own report (`timing: after_closeout`) after
that task, before `done`. The typed result and Alice's report cover the phase
after worker collection (#357). Each worker submits once before close-out and
returns to the assignment loop until release. Timing labels describe protocol
phases. Claim verification and evidence are attributed to the agent.

Team retrospectives are submitted through the hub tools (§8), including for
workers on remote hosts. The prepared-run file prompts retired with #248.
The operator routes lessons to triage (#3), nits to the configured `nits_issue`
(#4 here), and substantial work through the §7.3 follow-up process below.
Report observations never automatically become findings, dispositions, or
forge posts.

`AgentCloseoutReport` is a strict common-package model (extra fields forbidden):
`summary` (nonblank text), `outstanding_items` (summary, optional `finding_id`,
HTTPS forge issue/comment `url` or nonblank `reason`), `lessons` (nonblank texts),
and `claims` (text, `verification: verified | unverified`, optional evidence,
required for verified). All lists are explicit, may be empty, and are bounded
to 100 entries; text is bounded to 8192 characters, URLs to 2048, finding IDs
to 128. A finding ID must exist in this run's typed reviewer findings. Evidence
is an attributed agent claim, never independently certified by the hub.

Dedicated collection, expected-author and report tables (DB schema v27) retain
run-keyed attribution, deadline, missing reason, report JSON, timing and receipt.
Workers submit via A2A; Alice submits through her orchestrator bridge. The
caller determines author and session: a payload cannot nominate an author.
Only expected run members may submit. Reject workers after release/loss, all
writes after finalization, and conflicting retries; identical retries before
release/finalization return the original receipt without another report/event.
Reports are at most 32 KiB serialized UTF-8 and A2A message parts at most 16 KiB;
the worker bridge splits larger JSON across bounded text parts. Submission and
receipt commit atomically under the same write lock as finalization and
release; a worker report queues its `closeout_report_submitted` inbox event in
that same transaction, while an orchestrator report returns its receipt without
an inbox event (#610). Existing MCP/A2A byte accounting includes these
operations.
An unsubmitted orchestrator report is shown as `awaiting_orchestrator_report`.
The `awaiting_report` status tracks workers still expected during collection.
Known loaded hub/operator credential values are rejected without echoing them
in errors or logs; this does not detect all secrets. Omit credentials and raw
transcripts. Reports are untrusted data and confer no operator authority.

Known worker loss immediately persists `worker_lost` for an unsubmitted report
in an open collection, even before the deadline or during a pause (#424).
Alice needs no further waiting for that author. Rejoining clears this provisional
reason before finalization and restores the original pause-aware window; it does
not extend an expired deadline. If the unpaused deadline has already passed,
that rejoin reclassifies even a `worker_lost` reason stored at expiry as
`deadline_expired` on the next read or finalization; submission remains closed.
Reads and read-only status also reflect known loss in collections created before
this policy. Expiry persists explicit worker missing reasons (`deadline_expired`,
`worker_lost`, or `agent_released`); an early
release records `agent_released`. Submitted reports take precedence over loss.
Alice can still submit after the worker deadline, until finalization. `done`
freezes collection, preserves known loss even before the deadline, and records
other remaining missing authors (`run_finalized`), serialized against submission.
Rejoining after finalization cannot alter the frozen reasons. Missing reports
never prevent release or done, and collection introduces no approval/merge gate.
Operator abandonment uses the same finalization operation and refuses late
submissions, including retries.

**Operator closeout views (#356).** `robomate status` and `--json` show the
current run (or the most recent run when none is live). The additive `closeout`
object has `state` (`not_requested`, `collecting`, `finalized`), `deadline`,
`submitted_count`, `expected_count`, `submitted` (author and timing), `missing`
(author and reason), and `export_error` (null or the exception class of the
outstanding export failure for the displayed run). The top-level
`closeout_export_errors` list
contains `{run_id, error}` for every outstanding export failure, including
completed runs hidden by an active or newly activated queued run; successful
retry removes that run's entry. No report text appears. This is a pure read:
it neither consumes events nor persists expiry; pending expiry is projected
without a state change.

After committing `done` or `abandoned`, the hub exports each requested collection
beside the manifest, in `runs/<run_id>/closeout/`. Submitted retrospectives use
`report-<ordinal>.md`. Ordinals use only ASCII
digits and never derive paths from authors, so unsafe or colliding names cannot
escape or overwrite another author's report. Each report includes author, kind,
timing, submission time, summary, outstanding items, lessons and claims with
verification/evidence, explicitly labelled agent assertions, not hub certification.
`index.json` lists every expected author: submitted entries include report ID,
submission time, timing and filename; missing entries include a reason. The index
is written after the per-author files. Each file is atomically replaced, so an
interrupted export is retryable. Export failures never undo or block the terminal
transition. They are logged and visible
in status. The hub records completion after writing the run report and, when collection
was requested, its retrospective files and index. Incomplete exports retry on each
start. Deleting exported files or the run directory is final. Reports remain in
`hub.db` until the hub state is removed. A purge command is out of scope.

Exports say they are untrusted agent data conferring no approval or authority.
Stored values are literal text in fenced code blocks; line breaks are preserved, and
control/nonprinting characters (including C0/C1, ESC and bidi controls) are rendered
as visible escapes; closeout
status author names receive the same control sanitization. Report text never causes
execution, link following or automatic issue/lesson/nit filing. POSIX exports use
0700 directories and 0600 files. On Windows the state directory must inherit a
private per-user ACL; POSIX modes do not establish Windows access control. These
are sensitive run artifacts: review them before sharing. The exports are readable
with the hub stopped.

**Counter reservations (#408).** Ordinary runs do no roadmap decision comment
or completion edit. `Closes #N` closes the issue and triage maintains the plan.
Only a counter-using run reads or edits the run's reservations issue. The
implementer claims a unique value before code uses it (advancing the next value
with the shared-body procedure) and states the reservation in the PR/MR, and
the reviewer checks it (§5). On a stale snapshot, re-read and rebuild rather
than overwrite another claim. The reviewer verifies the code's claimed value
and in-flight uniqueness; Alice verifies the shared claim was recorded and
reviewed before merge. A hub log alone is insufficient. If no
authoritative target is supplied or readable, ask the operator before using a
counter. After merge, close out only the used claim as shipped; release an
unused claim if dropped or abandoned without rewinding over other claims.
A supplied target alone requires no post-merge reservations task. This does not
remove other explicit close-out steps or follow-up handling; legacy prepared
runs retain their durable goals.

**The close-out task.** After MERGE (or after approval, with `deliver: pr`), the orchestrator
assigns the run's implementer a `closeout` task (another implementer if that one is lost).
The hub appends to the orchestrator's instructions, and stores on the task:
- **pending findings** — every non-blocking finding from this workflow's reviewer results
  whose ID no later implementer result lists in `resolved_finding_ids`. This is a set
  difference over typed fields (finding IDs are `r<round>-<n>`); disputed findings stay pending.
- **steps** — `closeout_steps`, verbatim and indexed.
- `nits_issue`, `followup_label`, and the PR/MR URL.

The snapshot is returned as `closeout_context` on assignment, full held redelivery,
and takeover reattachment; the hub validates completion against this stored context,
not later configuration edits. Duplicate finding IDs retain their review provenance.
A historical reviewer result using the same ID as blocking and nonblocking carries a
`blocking_and_nonblocking` marker. A historical implementer result listing an ID as both
resolved and disputed leaves it pending with a `resolved_and_disputed` marker. Both
markers identify their source task.
The orchestrator may add items of its own as free text. Out-of-scope observations by the
reviewer arrive as non-blocking findings (reviewer guide), so they flow through automatically.

**`CloseoutResult`** (new typed body; additive, so wire `hub.schema_version` stays 1):

```
outcome: completed | blocked | failed
items:   [{source: "<finding id>" | "implementer" | "orchestrator",
           summary, action: issue | nit | none, url?, reason?}]
steps:   [{index, done, url?, note?}]
summary
```

Validation (a `completed` result that fails any rule is rejected with a clear error and the
task stays open):
- every pending finding ID appears in `items` exactly once; unknown finding IDs are rejected;
- `issue` and `nit` require `url`; `nit` requires `nits_issue` to be configured;
  `none` requires `reason`;
- every step index appears exactly once; `done: false` requires `note`. Empty lists are
  valid when no findings or steps are pending; blocked and failed outcomes retain their
  explanation and are not completed close-out.

Follow-up issues carry `followup_label` and reference the PR/MR and the finding ID.

**The `done` check.** Pass the run's `run_id` to `set_workflow_status(done)`.
The hub refuses completion, naming what is missing, unless:
1. A fresh forge gate read matches the run's bound PR/MR and approved head.
   For `deliver: merge`, the forge must report `merged` and its actual merge
   commit SHA, recorded separately from the approved head. For `deliver: pr`,
   it must report `open` with the normal CI, base and mergeability checks passing.
2. a `closeout` task for this workflow has a completed typed `CloseoutResult` (unless
   `closeout: false`); a legacy raw task result does not satisfy this check.

The completion transaction rechecks the run and binding before applying the
result. Retrying for the same finished run leaves its successor untouched.
Steps reported `done: false` appear in the report and allow completion.

**The run report.** The hub renders the report from a consistent snapshot of its
stored run data. It includes the run status and policy, statement source, link when
recorded and SHA-256, agent profiles and harnesses, review rounds and references,
the bound PR/MR, the approved head and the separate merged SHA. It lists every typed
finding, including blocking and previously resolved findings, with its recorded
resolution, disposition and destination, or an unresolved marker. It includes all
close-out steps, their notes and links, and the reason for every `none`. Missing
historical evidence is labelled `not recorded`. The report distinguishes disabled
typed close-out from retrospective collection that was never requested.
The agent retrospectives appendix shows each report's author, kind, timing,
summary, outstanding items with URLs or reasons, lessons, and verified or
unverified claims with any evidence. Every expected author who did not submit
appears with a reason. The appendix uses the per-author export renderer and
labels the contents as untrusted agent assertions that confer no authority.

After committing `done` or `abandoned`, the hub
atomically writes `runs/<run_id>/report.md` inside its state directory (§4).
The same completion record covers the whole set of exports. An export that was
already marked complete keeps that status, including after an operator deletes
its files. The reader can still render from the database. Export files are
private, and the report contains untrusted values in literal fences with visible
control escapes, using the same rendering as the retrospective exports.
The abandonment report records the operator's reason and time, partial work,
canceled tasks, the last recorded PR/MR state, and outstanding obligations.
It makes no delivery assertion. Abandonment preserves branches, worktrees and
forge state. Route outstanding counter claims through Alice and the operator.

`robomate report [run]` requires the operator credential and reads from the selected
hub, with no forge queries or state changes. With no argument it picks the live run
or the newest terminal run in that hub. An explicit unknown run ID is an error.
A run still in progress is labelled Draft and receives no exported report file.
Final files can also be read offline. `robomate status` shows delivery state,
unresolved finding count, incomplete close-out step count, and submitted and
expected retrospective counts without report prose.
The operator reads the report when they choose and triages `followup_label` issues
in the forge.

### 7.4 Asking the operator
An escalation is `ask_user(question, options?)`, answered with `robomate answer`. `ask_user`
queues the question and sets `escalated`; `robomate inbox` lists it; `robomate answer <id>
<text>` (or `--option N`) answers it once through the operator-only `hub.answer` (#130); and the
orchestrator receives a `user_answered` event. It is for escalations (the PoC rails), not
routine close-out. For the joined team, asking in chat is no longer an escalation path:
only an answer given with `robomate answer` is an operator decision. The inbox makes a
headless orchestrator possible and is the channel a future dashboard uses.
The inbox lists open questions from the live run. After a run ends, direct reads
retain each question's original answer or withdrawal status and its run identity.
The hub refuses answers to terminal-run questions. Run-scoped work events from
terminal runs stay in history. The run-scoped `workflow_abandoned` control event
wakes Alice to reconcile the queue and cannot source an assignment.

Launchers also raise informational operator notices (#1160), for example one
fast-exit loop notice with the agent, exit code, last harness error, attempts
and next retry time. `robomate status` and `robomate inbox` show active notices
for the live run; a notice never pauses or escalates the workflow, clears when
the agent recovers (a resumed run outlives the fast-exit threshold or makes
hub-visible progress), and clears when its launcher stops. `inbox --json` keeps
printing the open-question list; `status --json` carries `operator_notices`.

For a question solely about waiting for, canceling or reassigning an unfinished
task, `ask_user` may carry `waiting_on_task_id`. For a recovery question settled
by a lost worker returning, it may instead carry `waiting_on_agent`. The hub
records that worker's workspace identity and the current event-id boundary.
`withdraw_question(question_id, reason, event_id)` lets the asking actor/session
close a bound question after a later `task_completed` event and a completed
task, or after a later `agent_checked_in` from the bound worker in the same
workspace and run. `robomate inbox` and `robomate status` show that check-in
time while the question is open. The hub retains the withdrawal time,
actor/session, reason and settling event. Its answer fields stay NULL.
The inbox and status count only questions neither answered nor withdrawn.
`hub.operator_answer` reports `status: withdrawn`, never operator authority;
`hub.answer` refuses a withdrawn question. The workflow remains escalated until
explicitly resumed with no questions open, and the resume decision distinguishes
operator answers from withdrawals. Authority questions must never carry a wait
binding or be withdrawn to bypass review, CI or operator-only actions (#131/#132).
Legacy questions and another session's questions still require an operator answer.

### 7.5 Resume (#18, reduced; #19)
- **Hub restart:** `robomate up` in the owning checkout reuses the hub's state, `hub_id`, name,
  and port. Bridges reconnect with backoff under the same
  instance ID; an interrupted hold is re-issued. Agents see at most a retried call.
  The hub reloads the last explicitly joined orchestrator's session identity from
  its database. Ordinary calls from a superseded session receive `CONFLICT` after
  restart. A different session must join with `takeover=true`. During a live
  workflow, any orchestrator join must also match the stored seat (§5).
- **Agent restart:** join with `takeover` → task reattached (§5).
- **Orchestrator restart:** join as orchestrator → re-briefing in the join response; the guide's
  "On resume" procedure reconciles durable results, event deliveries, and the
  current forge head before acting. A merged PR can still have a live run.
  Verify its approved head and merge commit before resuming WRAP-UP, then
  recover any existing collection, closeout assignment, or terminal result.
  Hub startup retries unfinished terminal report exports. An already activated
  successor keeps its own run identity and cannot use the prior run's events
  or unanswered operator questions.
- **Operator-assisted recovery:** Denise (§5.1) can help inspect failures and use the
  launcher's guarded `resume` command with the operator's authorization.
  Her startup and report remain usable while hub HTTP/MCP is unavailable.
- **Host standby (#19):** the sweeper detects a wall-clock jump against the monotonic clock and
  grants a grace window before declaring anyone lost, expiring task/event leases, or
  reporting stalls. A forward wall/monotonic discrepancy over 5 seconds, or a gap
  between sweeps longer than `HUB_LOST_AFTER_S` on both clocks, queues a durable
  `host_paused` diagnostic and logs it to stderr. The latter also covers hosts whose
  monotonic clock advances during sleep. Grace lasts `HUB_LOST_AFTER_S` on the
  monotonic clock from detection; another detected pause restarts it. Heartbeats
  remain accepted throughout; overdue leases and silent workers are assessed again
  after grace. Task leases that were live before a clock jump and their renewal-cap
  anchors shift by the detected pause, preserving the maximum active duration.
  Queued events remain deliverable. This is an in-process safeguard,
  not restart reconciliation. See [host standby checks](development/host-standby.md).
- **Tests:** the component crash-point harness and the combined delivery and
  closeout scenarios in `tests/test_resume.py`, including a pytest-owned HTTP hub
  kill/restart. The MVP acceptance runs supply live harness kill/restart evidence.

### 7.6 Post-run review (#803, #807, #808, #913, #926; promoted by #802 Step 4 / #1065)

**Purpose and boundary.** A post-run review is an offline, report-only review of one
terminal (`done` or `abandoned`) run: what the issue asked, what the change request did,
whether it meets the letter and intent, and what should become an issue, a lesson, a nit
or a live-validation entry. It is an **operator script, not a hub workflow**: no join, no
assignment, no hub state change, and it runs hub-free (the hub may be stopped). It is
separate from close-out (§7.3, the team's own typed dispositions) and from Denise (§5.1,
interactive diagnosis and repair); it shares settings code with Denise but neither role
substitutes for the other. The review itself files nothing — propose-only forge use is a
prompt instruction, and forge credential scopes remain in effect — so filing happens only
when the operator asks in the follow-up (§7.6 below). MCP is disabled for the review and
the launch strips hub and agent environment variables.

**Entry points.** Three shipped surfaces, all in the optional operator launcher tooling:

1. `agent-launcher.py post-run --hub <checkout> --run <run-id>` writes the headless
   review for a finished run (#803). Its default reviewer resumes Charlie's recorded
   conversation for the run; `--agent alice|bob` chooses another saved conversation and
   `--agent fresh` (with `--harness`, `--model`, `--effort` overrides) starts a new one,
   defaulting to Charlie's harness when it is Claude Code or Codex. The prompt is the
   versioned template (`guides/post-run-prompt.md`) unless `--prompt-file` overrides it;
   the lessons, nits and live-validation issues it checks come from settings, because
   another repository will not have them.
2. `start-run.py` triggers it automatically with `post_run_mode = "off"` (default),
   `"auto"` or `"interactive"` and the `post_run_*` settings (#807). `auto` runs the
   review in the foreground after the team launchers exit and the hub `start-run.py`
   started stops; `interactive` then opens `ask post-run` in the same terminal. A
   failed, refused or timed-out review never changes `start-run.py`'s exit code and
   prints a manual retry command carrying the same settings. Ctrl-C during the run
   skips the review.
3. `agent-launcher.py ask post-run --hub <checkout> --run <run-id>` reopens the
   conversation the review ran in, with its hub tools off (#913). It reads the first
   review's `record.json` (a `rerun-*` record is not read), keeps the review's sandbox
   and token-directory deny, carries an `unsandboxed` opt-in from the record without
   passing the flag again, and refuses with a next step when there is no record or no
   conversation ID. `--fork` keeps the original transcript.

Isolation follows #808 and #926: Claude Code runs in its restricted shell sandbox with
the exported evidence directories added as working directories (`--add-dir`, never the
token directory or an ancestor of it); Codex runs by default in a read-only shell
sandbox with forge networking, with a warning that it has no per-path `denyRead` for
the token directory or `hub.db`; OpenCode and native-Windows Claude Code require the
explicit `--allow-unsandboxed` opt-in. AntiGravity and Devin have no post-run adapter:
use a fresh review on a supported harness.

**Output.** The first review saves `report.md`, `prompt.md` and `record.json` under
`<state>/runs/<run_id>/post-run/`; each rerun saves its own files in a `rerun-*`
subdirectory (§4). `record.json` records the harness, model, effort, workdir, outcome,
denials, isolation mode, and the review's conversation ID with its `conversation_source`
(`saved`, `launcher` or `harness`; `null` with a `conversation_note` when the harness
printed no ID). Exit 0 is a complete report, 1 a harness failure with no final report,
2 a launcher refusal, 124 the one-hour (configurable) local limit, and 130 an
interrupt; an incomplete report is still saved and marked.

**Persisted sessions and cleanup (#913, PR #930).** Since PR #930 a post-run review no
longer runs in an ephemeral session: a fresh Claude Code review takes the launcher's
exact `--session-id` without `--no-session-persistence`, a saved Claude Code review
resumes with `--fork-session`, Codex `exec` runs without `--ephemeral`, and OpenCode is
launched as a normal persisted session. That persistence is what lets `ask post-run`
reopen the review. The session lives in the **harness's own store, not in hub state**:
the hub's `post-run/` directory above holds only the report, prompt and record, and
`<state>/sessions/<agent>.jsonl` is robomate's launcher evidence for the team agents,
not the reviewer's transcript. Concretely, by harness: Claude Code transcripts are
`<CLAUDE_CONFIG_DIR|~/.claude>/projects/*/<conversation_id>.jsonl`; Codex rollouts are
under `$CODEX_HOME/sessions` (default `~/.codex/sessions`); OpenCode sessions are in
the store `opencode session list` reads (by default under `$XDG_DATA_HOME/opencode`,
default `~/.local/share/opencode`). No robomate command deletes these sessions:
`robomate clean` removes agent worktrees, local agent branches and recorded temp areas
and keeps durable hub state and run reports (§6), and it does not reach a harness
profile. To clean up, the operator finishes any follow-up, then deletes that one
conversation from the harness's own store (the transcript or rollout for the recorded
ID, identified through the harness's session list — never a whole profile) and, when
the report itself is no longer wanted, the run's `post-run/` directory; deleting the
record makes `ask post-run` refuse with its no-record next step. A saved review may
resume a team agent's own conversation (Claude Code forks it), so check
`conversation_source` in `record.json` before deleting anything still needed for
`ask <agent>` or resume. Until the operator does this, transcripts persist in the user
profile and grow with each review; the MVP has no automatic purge.

**Reused hubs.** `start-run.py` skips the automatic review — in both `auto` and
`interactive` mode, so no follow-up is opened either — when it **reused a hub it did not
start** (`post-run skipped because this command reused the hub; retry after shutdown`),
and likewise for a restarted operator-owned hub, an escalated workflow, or another
workflow pending at shutdown. The reason is ownership: `start-run.py` does not stop
hubs it did not start, and a review needs a terminal workflow whose team launchers have
exited, which a still-running reused hub cannot promise. The manual retry procedure is:
wait until the reused hub has shut down (`robomate down` in its owning checkout, or it
stops itself) and the selected workflow is `done` or `abandoned` with the team
launchers exited, then run the retry command `start-run.py` printed (the canonical
`agent-launcher.py post-run --hub <checkout> --run <run-id>` form, with the same
`post_run_*` settings and `--launcher-wait-s`), in any terminal; the hub being stopped
is fine. Before reviewing, post-run waits for the team launchers' locks to clear —
bounded by `post_run_launcher_wait_s` (default 120 s) when `start-run.py` requests it,
and at once-refusal for a manual run unless `--launcher-wait-s` is passed (#1024).

**Cross-references.** This section states the promoted behaviour only; these shipped
fixes keep their own scope and are not re-specified here: #945 (the remote-branch check
uses the forge API through the operator's CLI login instead of a bare
`git ls-remote --heads origin`, which a sandbox's hidden SSH keys would fail), #1024
(the bounded, configurable launcher-lock wait above), #1042 (missing native-Windows
launcher logs and session telemetry are an evidence-availability defect owned there; a
review treats listed-but-absent evidence as missing, never as empty), and #1064
(native-Windows Codex evidence reads depend on the ACL inheritance fixed there, with
`token/` keeping its protected boundary).

---

## 8. Tool surface (served by `robomate mcp`)

One static tool list for every session; the hub enforces role. Tool schemas are counted in
the token budget (§11). **Settled in M6 Step 5 (#1059, closing #22): keep one
static catalog, trimmed — no per-role projection via
`notifications/tools/list_changed`.** Step 2's baseline
([evidence](evidence/m6-baseline-20261223.md)) did not trigger the projection
exception: in the ordinary-work run the catalog was below 15% of estimated
context for every agent, so keeping the static list needed no live
`list_changed` probe. A single static prefix is prompt-cached by modern
providers after turn 1 (a dynamic list invalidates that cache on `join`) and
behaves identically across MCP clients; `robomate install --check-catalog`
stays a plain byte-for-byte comparison. The §15 open row is removed; the
trimmed catalog measures 19,537 bytes (7,589 description bytes) by
`dev/measure-tool-catalog.py`, down from 24,266 (8,517) at the Step 2
baseline, by removing generated schema `title` annotations and tightening
descriptions without dropping any parameter, return field, or constraint.
This surface is for joined agents. Denise (§5.1) has no hub MCP connection; she uses local
tools and supported operator CLI commands, without consuming events or taking a session.

| Tool | Who | Change from PoC |
|---|---|---|
| `join`, `whoami` | any | Only tools callable before `join`; worker `join` over A2A; `whoami` over `GET /whoami` (#238) |
| `await_assignment`, `get_role_guide`, `report_progress` | worker | adds the durable `closeout_requested` response (§7.3); NEXT uses the joined instance’s hold cap (§9.2); `get_role_guide(role, force=False)` fetches conditionally (`If-None-Match` on the quoted SHA-256 ETag of the composed guide, §4.2) and returns `unchanged (<sha256>)` on a hub `304`, a response that satisfies the fresh-guide check, while `force=True` always returns the full guide; paged orchestrator fetches validate the bridge's session copy on page 1 and serve later pages from it (#22 Step 4) |
| `request_closeout_reports(run_id, timeout_s=None)`, `get_closeout_reports(run_id)` | orchestrator | **new** (#215): durable bounded pre-release collection; submitted reports and explicit missing reasons (§7.3); omitted `timeout_s` uses run `closeout_wait_s` (default 300 s, maximum 1800 s, #386) |
| `submit_closeout_report(run_id, report)` | worker, orchestrator | **new** (#215): the team reporting path, one strict retrospective per run/author; worker A2A submission, caller-derived attribution, identical-retry receipt until release/finalization (§7.3) |
| `submit_result` | worker | accepts `CloseoutResult` for `closeout` tasks (§7.3) |
| `ask_orchestrator` | worker | Question waits use the joined instance’s hold cap (§9.2) |
| `get_operator_answer(question_id)` | worker | **new** (#129): reads `hub.operator_answer`, so a worker can check an operator decision it is told of |
| `get_statement(sha)` | worker, orchestrator | **new** (#9) |
| `start_workflow` | orchestrator | Starts a queued workflow or creates one from a statement |
| `get_state` | orchestrator | adds run summary, queue, close-out status, listening state; compact by default: terminal (`completed`/`failed`/`canceled`) tasks keep identity and outcome fields only, and `full=True` restores their stored summaries/results for restart/reconciliation (#1059; open tasks are never trimmed) |
| `wait_for_event` | orchestrator | new event kinds `work_submitted`, `user_answered` (payload `question_id`, `answer`; #129), `ci_settled` (payload `workflow_id`, `pr_url`, `head_sha`, `ci`, `checks`; #621), `ci_watch_expired` (payload `workflow_id`, `pr_url`, `head_sha`, `deadline`; #621), and `orchestrator_action_due` (#937); waits use the joined session’s hold cap (§9.2) |
| `assign_task` | orchestrator | adds `statement_sha256` and role `closeout` (hub snapshots and appends pending findings and steps); refuses incompatible standing role (-32602, naming the agent's standing role; #238); refused (-32002) while `escalated`, naming the open question ids (#132) |
| `reply`, `set_task_state`, `release_agent`, `log_decision` | orchestrator | unchanged |
| `set_workflow_status` | orchestrator | `done` requires `run_id`, fresh delivery evidence and typed close-out (§7.3); `escalated` refused (-32602), since only `ask_user` escalates; leaving `escalated` refused (-32002) while any operator question is open, and its decision row distinguishes answered and withdrawn questions, each tied to it by `operator_question.resumed_by` (DB schema v16); with none open, a legacy escalation resumes (#132) |
| `check_merge_gate` | orchestrator | forge-dispatched by the hub's forge in `hub.json` (§10): `gitlab` → `GitLabGate`, anything else → GitHub; persists a CI watch for an open change request with pending, cancelled or no-checks CI, or unknown mergeability (#621, #810); same report shape; refused (-32002) while `escalated`, naming the open question ids (#132) |
| `ask_user(question, options?, waiting_on_task_id?, waiting_on_agent?)` | orchestrator | Holds the question, sets `escalated` with an attributed decision row, and returns `question_id`. An optional binding allows withdrawal after task completion (#171) or a lost worker's return to the same workspace (#502). |
| `withdraw_question(question_id, reason, event_id)` | orchestrator | Closes the asking session's bound question on a later matching completion or check-in event. The hub records the withdrawal without granting operator authority. Resume remains explicit. |
| `robomate inbox [--json]` | operator (CLI, not MCP) | **new** (#130): lists open questions (id, time, asking actor, question, options) from `hub.questions` and active launcher operator notices for the live run (#1160); `--json` stays the open-question list |
| `robomate answer <id> <text>` / `--option N` | operator (CLI, not MCP) | **new** (#130): answers one question through `hub.answer` with the operator credential and prints a confirmation; `robomate status` shows the open-question count |
| `robomate agent replace <agent> --model <id> [--harness <h>] [--hub <name>]` | operator (CLI only) | `hub.replace_agent` fences a worker's session and reserves its live-run task for a fresh join from its worktree (#907). |

When the orchestrator polls an idle inbox, the hub can deliver
`orchestrator_action_due` for an active run with an approved head, no open
task, and no open operator question. The `gate_recheck_due` reason prompts a
fresh gate read when no CI watch is active. The `closeout_assignment_due`
reason prompts WRAP-UP when worker collection is settled and CLOSE-OUT needs
assignment. The event carries the run identity and is advisory. MERGE and
CLOSE-OUT still use their existing evidence and task-chain source.

Stop the predecessor before letting another process write to the worktree.
Fencing rejects hub calls but cannot stop local edits. The harness defaults to
the last one recorded. Start the worker with the same standing role and the
requested launcher model (`HUB_MODEL`). A plain join returns `reattached_task`.
For a local hub with the old launcher stopped, append
`--relaunch /path/to/robomate/scripts/agent-launcher.py` to run the launcher's
`start` command in the foreground. This starts a fresh conversation. If startup
fails, check `robomate status` and retry the launcher while the task is still open.
The normal lost-worker and lease deadlines apply.

The hub queues `agent_replaced` for Alice with both profiles and task IDs.
The worker must have a task in the live run. Check its latest task before
replacing it. An open task keeps its ID. A failed, canceled or completed task
gets a successor with the prior instructions and a continuation note on the
same branch. This can repeat a completed review or close-out, so use replacement
only when the work should continue. The replacement event cannot source new work.
The next matching check-in consumes the reservation and records actual model
usage. Finishing the task also clears any unused reservation.

`agent_released` is a hub-only event record (#20). `release_agent` and the
`on_done: release` sweep write one record in the same transaction for each agent whose
status changes, attributed to the run. It is never queued, delivered or acknowledged
through `wait_for_event`, and it is not a task source; `robomate log --timeline` shows it.
A release with no live run is hub-scoped and labelled as such.
When an explicit release cancels an open task, the hub also writes a recorded
`task_canceled` event attributed to the task's run. A worker's existing session
still receives the release marker after a hub restart, until a fresh join or a
new run supersedes the release.

**Bridge compatibility (#215).** The additive wire version remains 1, but a
pre-#215 worker bridge does not understand `closeout_requested`: it interprets
that response as an assignment with an empty task ID. Repeated waits can
redeliver it immediately until the bounded collection deadline (at most 1800
active seconds), after which its report is recorded as missing. The hub
creates no task or report from that response. Operators should upgrade hub and bridges together and
restart long-lived bridge processes when upgrading; workers do not perform
that lifecycle action. Current bridges and mock consumers handle the response
explicitly.

**Worker result schema compatibility (#504).** Worker `join` calls
advertise their bridge package version and a fingerprint of their typed result
schemas. The hub compares these with its own version and the schemas it
validates by task role. A version mismatch with a matching fingerprint warns
in the hub log, the `agent_checked_in` event, and the current worker profile
in `get_state`. A fingerprint mismatch refuses registration with an error
and logs the reason. Older bridges may omit the fingerprint. They register
with an `unverified` warning so Alice can ask the operator to update the shared
install before assigning work. These metadata fields are additive. Wire
version 1 and the typed task result bodies stay unchanged.

The orchestrator operations move from in-process MCP to an authenticated HTTP JSON-RPC route
on the hub; the worker A2A route is unchanged. `robomate status/submit/inbox/answer` use the same
route with an operator identity; `robomate abandon` and `robomate report` are operator-only.
`hub.abandon(run_id, reason?)` uses the run ID the CLI read from the selected
hub. Repeating that request returns the original abandoned outcome even after
another run starts.
The first operator methods on this route are `hub.info` and `hub.shutdown` (M1 Step 2),
followed by `hub.heartbeat` for orchestrator session liveness (M1 Step 4).
From M1 Step 3 it also serves the orchestrator operations, named after today's tools, with
the tool arguments as `params` (an object) and the tool's dict as `result`. Errors carry a
stable `code` and the original message: -32602 invalid params (including argument
validation), -32001 not found, -32002 conflict, -32003 payload too large, -32004 merge gate
unavailable, -32005 operator credential required, -32603 anything else.
Every orchestrator operation carries `X-Robomate-Actor` and `X-Robomate-Session` and is refused
without them; `hub.info`, `hub.status`, and the read-only `hub.questions` (open operator
questions), `hub.operator_answer(question_id)` (the question, its answer and answer time, or
`unanswered`; not found is -32001) and `hub.get_statement(sha256)` (the statement text verbatim;
unknown SHA is -32001; M2 Step 4) need only the bearer token (#129), as does `hub.snapshot`,
the operator's before-snapshot for a manual resume (#146: hub ID, workflow, current session,
open tasks, unacknowledged deliveries; it accepts no session and leases nothing). Bearer-only
launcher notice methods `hub.raise_operator_notice(workflow_id, agent, kind, exit_code,
last_harness_error, attempts, next_retry_at)` and `hub.clear_operator_notice(workflow_id, agent,
kind, reason?)` maintain one active `operator_notice` per live workflow/agent/kind without
changing workflow status (#1160); both leave an `rpc_audit` row. Operator-only methods,
`hub.shutdown` first, also need `X-Robomate-Operator` with the operator token that `robomate up`
creates beside the machine registry (#128). `hub.answer(question_id, answer)` is one (#130): it
records the answer, its time and actor `operator`, and queues `user_answered`; an unknown id is
-32001 and a second answer to a question is -32002. `hub.submit(statement, policy?, source?)` is
operator-only (M2 Step 4): it stores bytes verbatim with SHA-256 (12 KiB cap, #10), resolves policy
from configuration layers plus `--policy` overrides (`allow_no_ci="auto"` probes CI), runs the
policy-dependent forge checks from the hub's shared functions (strict refuse, incl. Unsupported
settings; no origin refuses), queues a workflow and emits `work_submitted`. Each call other than
`get_state`, `get_statement`, `wait_for_event`,
`hub.info`, `hub.status`, `hub.snapshot`, `hub.heartbeat`, `hub.record_calls`, `hub.questions`,
`hub.operator_answer` and `hub.get_statement` leaves an `rpc_audit` row (actor,
session, method, outcome; never params), as does each orchestrator session takeover.

---

## 9. Harness support

### 9.1 Install
`robomate install <harness> [--scope user|project] [--with-rules]`
writes one static server named `robomate` at the selected scope. Its argv is
`robomate mcp --harness <harness>`. The entry resolves the executable on the
harness PATH and carries only client settings such as the process timeout
budget. Project entries can be committed and shared across worktrees.
User scope is the default. Project scope targets the current Git worktree
root. `--with-rules` adds a scoped join instruction where supported.

For a tool install, put the tool bin directory on the harness PATH. For a
checkout install, use the checkout's synced environment or a local launcher
that forwards to `uv run --locked --project <robomate-checkout> robomate`
without changing cwd. `install --project <robomate-checkout>` asserts that
the PATH executable serves that checkout, including when launched from a
different repository. Migrating a path-pinned entry checks its previous
source before converting it to portable argv.

| Harness | User config | Project config |
|---|---|---|
| Claude Code | `~/.claude.json` or `CLAUDE_CONFIG_DIR` | `.mcp.json` with named approval |
| Codex | `${CODEX_HOME:-~/.codex}/config.toml` | Trusted `.codex/config.toml` |
| OpenCode 1.x and 2.x (**1.x deprecated**: kept in the code but not tested, not fixed, and not covered by acceptance runs; use 2.x — see [OpenCode version support](user-guide.md#opencode-version-support), [#518](https://github.com/RoboNater/robomate/issues/518)) | `opencode.json[c]` under the XDG config root or `~/.config/opencode` | `opencode.json[c]` |
| AntiGravity CLI | `~/.gemini/config/mcp_config.json` | `.agents/mcp_config.json` on supported versions |
| Devin CLI / Local | POSIX `$XDG_CONFIG_HOME/devin/mcp_config.json` (default `~/.config/devin/mcp_config.json`), Windows `%APPDATA%/devin/mcp_config.json` | CLI `.devin/mcp_config.json` |
| Cline IDE | `cline_mcp_settings.json` on the extension host | Unsupported |

`robomate install --list` prints one verdict line per harness (`OK`, `STALE`,
`MISSING`, `NOT DETECTED`) with a short cause and one fix, shortening home
paths and showing the bridge source once. `--verbose` retains the full audit
detail: locally detected versions and tiers, scopes, effective entries and
shadows, timeouts, approvals and skill state. `robomate install <harness>
--list` fails for a stale or unverified installation. `robomate install
--check-all` runs the same audit for every detected harness: exit 0 when every
detected harness is current, 1 for stale, missing or mismatched, and 2 when it
cannot probe the bridge or read a configuration file. The read-only check
initializes the MCP stdio bridge and reads its catalog and input schemas before
any hub connection. `robomate install --check-catalog` runs that comparison
independently of harness configuration. Reinstall
refreshes the named entry and backs up files it changes while preserving
unrelated settings and existing restrictions. A new bridge or a client
reload picks up changes. The local audit covers discoverable files.
Launch-specific client flags and enterprise settings can impose additional
constraints.

Both scopes install the `worker` and `alice-orchestrator` skills into
the harness's primary skill directory. Links point into the checkout or tool
artifact identified by the selected executable. A native Windows link is a
junction. The installer reports link failures and copies the canonical tree
as a fallback. The read-only audit checks file contents, link targets, and
retired names in effective discovery roots, including shared roots. Where a
root is shared with another configured harness, a stale link is retargeted only
when every sharing harness resolves to the same source, and the installer names
the harnesses it also serves; otherwise it refuses, naming each source.
Reinstall
backs up stale and retired skills outside those roots. Project skill paths are
locally excluded from Git and must be installed in each worktree.

One Devin user entry serves the CLI and Devin Local. Cascade is not a
certification target. See [Configure the MCP bridge](user-guide.md#configure-the-mcp-bridge)
for setup and migration commands.

### 9.2 Harness profiles
The common profile table is versioned with robomate and keyed by harness and mode.
It records the supported client range, hold limit, config locations and timeout units
by scope, approval controls, bridge and agent grants, and continuation support and
limits. Supported settings can be provisional. Only evidence for the exact client,
mode, settings and grants establishes a certified tuple.

| Harness and mode | Profile maximum |
|---|---|
| Claude Code, interactive | 100 s, below the 120 s auto-background threshold |
| Claude Code, print | 1780 s with the installed 1900 s budget, below the observed 1800 s idle abort |
| Codex, OpenCode and Antigravity CLI | 1800 s with matching timeout configuration |
| Devin, Cline, unknown clients or missing advertisement | 100 s fallback |

At authenticated join, the hub binds a ceiling to the worker instance or
orchestrator session. It takes the minimum of the profile maximum, the advertised
client budget minus a 15 s HTTP margin, and the hub's `HUB_MAX_WAIT_S`. The bridge
reads the configured budget from `HUB_MCP_TIMEOUT_S` and may advertise a lower one.
A long profile requires a matching harness and mode with launcher or install
provenance. An agent's declared harness alone qualifies for the short fallback.
The launcher advertises the mode it actually runs: an interactive launch keeps
`interactive` rather than the harness's headless label, and a headless launch of
a long-profile harness fails its MCP preflight when the static entry advertises
no sufficient budget.
The advertisement is an object with `mode` and `client_budget_s`. Worker A2A
uses `hub.wait_advertisement` metadata and the orchestrator uses the
`X-Robomate-Wait-Advertisement` header. The hub returns the effective
`harness`, `mode`, `max_hold_s` and any advertised `client_budget_s` in the
join's wait profile. The bridge
adds its effective `default_wait_s`.

`robomate status` reports that negotiated profile from hub memory, for workers
and for the current orchestrator session. It warns when a launched agent's hold
is the 100 s fallback or below the profile for the mode the launched bridge
reported, naming the effective and profile holds; a join at its full profile is
silent. The worker's launch mode travels additively as `hub.harness_mode`
metadata, and the orchestrator bridge sends it in the `X-Robomate-Harness-Mode`
header; older hubs ignore both, and the status fields are additive and
in-memory, so a hub restart or an older status client simply omits them. A
profile reported without a launch mode names it `unknown` rather than omitting
it. That covers both a manual bridge and a rejoin after a restart that
re-advertises only the budget. A fallback without a declared launch mode cannot
be judged, so status prints an informational
`wait profile: launch mode unknown, …` line instead of a warning; a known
negotiated mode is still compared directly and warns when it is short.

The bridge also records the negotiated profile durably as a `join` telemetry
event: `launch_mode`, `mode`, `max_hold_s`, `client_budget_s`, and `degraded`
with its reason (`fallback` or `below-profile`) when the status warning
condition holds. The record is written for launched agents and manual bridges;
an explicit join without a declared launch mode records `launch_mode` as
`unknown`. So a post-run review can find a degraded join. The event is written
only by an explicit join or registration: a bridge that survives a hub restart
restores its profile from heartbeat or call metadata and writes no `join`
event.

The same cap applies to omitted and explicit timeouts for worker NEXT, question
waits and the orchestrator inbox. A bridge can use its `HUB_DEFAULT_WAIT_S` to
shorten the omitted wait. Where the bridge leaves the timeout out of the
request, the hub clamps its own default. The hub rejects negative, non-finite
and boolean timeouts, permits zero for immediate polling, and validates the
inbox request against its 1800 s argument limit. The effective timeout drives
both wait dispatch and the activity deadline, which adds a 30 s grace. Wakeups, leases, heartbeats and
wall deadlines follow their existing rules. Close-out collection and merge gate
use their separate limits.

Takeover replaces the cap with the new join's negotiation. Orchestrator session
ownership survives a hub restart (§7.5). A session or instance without an
in-memory negotiation uses the fallback. The current bridge re-advertises on
heartbeat and when opening a hold so the hub can restore the ceiling for that
same session or instance.

The [hub token controls by harness](user-guide.md#hub-token-controls-by-harness)
record each launcher's read-deny support and its limits.

### 9.3 Certification — `robomate certify <harness>`
Generalizes the Step 4B endurance gate (robo-agents #30; #13). `robomate certify` starts a throwaway hub on a
scratch repo and prints a join line; the operator starts the harness and pastes it; `robomate`
then drives a scripted orchestrator:
- ≥ 3 assignment cycles over ≥ 30 min with no operator message;
- hold timeouts and retries; an `ask_orchestrator` timeout and reply;
- a task longer than `HUB_LOST_AFTER_S` with liveness intact;
- commit and push from the worktree (catches sandbox grants);
- `gh`/`glab` reachable and authenticated;
- a clean release.

Report: `~/.local/state/robomate/certify/<harness>-<version>-<date>.md` with pass/fail per
check, attempts, tool errors, and interventions
([`docs/poc-lessons.md`](poc-lessons.md): record every attempt, classify failures).
Results are summarized in `docs/harnesses.md`.

### 9.4 Tiers

| Tier | Harnesses | Gate |
|---|---|---|
| MVP | Claude Code, Codex, OpenCode, AntiGravity | certified |
| MVP if certified | Cline | IDE turn-ending is the risk; "not listening" + nudge is the fallback |
| MVP if certified | Devin (CLI, and Devin Desktop's Devin Local agent) | certified; Devin Desktop shares Cline's IDE turn-ending risk; "not listening" + nudge is the fallback |
| Post-MVP | Devin Cloud, RooMote | cloud-hosted: need an internet-reachable hub, per-agent auth, TLS |

Continuation: CLI harnesses that end turns get a thin, policy-free supervisor where one exists
(PoC `supervise-claude-code.sh`); others rely on "not listening" detection and a nudge.

Headless launch is optional and outside the core (M2 Step 10): `scripts/agent-launcher.py
start|resume <agent>` starts a harness in the worktree `robomate workspace` returns, with
the join line as its only prompt and the harness's grants as flags (no generated files),
resumes the same conversation with a fixed continuation whose join instruction matches whether
that conversation joined the hub before, and backoff, and
logs each launch with the hub's `run_id` to `sessions/<agent>.jsonl` in the hub's state
directory (or `--sessions-dir` on a remote host). Its `ask` entry opens a saved conversation
offline with the hub tools switched off and the supported harness sandbox grants applied.
Its `doctor` entry starts Denise (§5.1) from the selected run's local files, without join
or MCP. The `robomate` CLI gains no launch command in M2.

M3 Step 6 keeps the launcher a script and **per workflow**: it follows one workflow through
terminal state and release, then stops, and the stop message names a fresh `start` for the
next queued or new run. `on_done: standby` and queued runs keep hub rows but do not extend
supervision; a foreground `start-run.py` also stops the hub it started at `done` and warns
when a worker row is still `idle` or `busy`, so standby workers it did not launch itself
need a fresh start with the next run (keeping the hub up is post-MVP
[#842](https://github.com/RoboNater/robomate/issues/842)); a fresh start never adopts an
earlier workflow's conversation, task or kickoff,
an automatic resume stops when the hub moved to a successor workflow, and a manual `resume`
refuses a different hub or workflow. If a standby conversation is still live when the next
run activates, stop its launcher before starting the fresh one, so the conversation and its
supervision belong to the run being worked. No `robomate supervisor` subcommand and no
persistent cross-workflow supervision is added in the MVP. `robomate status` derives "not
listening" from the hub's hold/task/activity fields (§5) and prints the operator's nudge or
exact-session remedy. The per-harness adapter contract is:

| Harness | Interactive start and resume | Exact-ID capture | Hub-free `ask` |
|---|---|---|---|
| Claude Code | Join or continuation is the first prompt | The launcher chooses the exact UUID | Supported: `--strict-mcp-config` with no MCP config |
| Codex | Join or continuation is the first prompt | This launch's new rollout under `CODEX_HOME/sessions`; otherwise the operator's ID | Supported: `mcp_servers.robomate.enabled=false` |
| OpenCode | Join or continuation is the first prompt | No automatic capture; the operator supplies the exact ID (`opencode session list`) | Supported: the robomate server is disabled in `OPENCODE_CONFIG_CONTENT` (2.x proof) |
| AntiGravity | The launcher prints the join or continuation for the operator; resume opens the exact conversation | No automatic capture; the operator supplies the exact ID from the harness session list | Refused until a tested per-launch switch disables the effective robomate MCP entry; reopen in a separate profile |
| Devin CLI | The launcher prints the join or continuation for the operator; resume opens the exact conversation | This launch's new session in `devin list`, or a headless launch's ATIF export; otherwise the operator's ID | Refused until a tested per-launch switch disables the effective robomate MCP entry; reopen in a separate profile |
| Cline and Devin Local | No launcher adapter: hand-start and paste the join or continuation | — | No launcher adapter |

`docs/development/agent-recovery.md#adapter-matrix` carries the operator commands and
remedies; real harness grants and versions stay with Steps 8–9.

---

## 10. Forge support — GitHub and GitLab

- **Detection** at `robomate up`: `github.com` → GitHub; a host in `config.toml: forge.gitlab_hosts`
  or known to `glab` → GitLab; otherwise `--forge`. Recorded in `hub.json`.
- **Agents use the CLIs** (`gh`, `glab`) with their own authentication, as in the PoC.
- **Merge gate** (`check_merge_gate`, forge facts): a `ForgeGate` interface with
  `GitHubGate` (the PoC implementation, now bound) and `GitLabGate`, chosen at hub start from
  the forge `up` recorded in `hub.json` (`gitlab` → `GitLabGate` bound to the origin project,
  `github` → `GitHubGate` bound to the origin repository, anything else → unbound GitHub; a
  hub without `hub_info` gets the unbound GitHub gate as today for tests and the `hub` entry
  point; restarts choose the same). It maps GitLab pipelines, `detailed_merge_status`, and
  diverged-commit counts to the same report shape, following
  [the GitLab feasibility study](feasibility-and-impact-of-supporting-gitlab-centric-workflows.md) §4.
  - **CI watch (#621, #810):** a pending, cancelled or no-checks CI reading, or
    an unknown mergeability reading, for an open change request in a live
    workflow creates a durable watch. The hub polls through the same forge
    adapter every 30 s and resumes watches on restart. A new head replaces the
    watched head and re-arms the watch without reporting that head's first
    reading as a settlement. A merged or closed change request or a completed
    workflow ends the watch. The hub queues `ci_settled` once for a reading
    outside that transient set, including when CI is already settled at
    registration; a `cancelled` or `no_checks` reading instead keeps the watch
    armed until the head's CI really settles. A subsequent foreground gate
    still gives those readings its usual bounded polling window.
    `ci_watch_expired` reports once per workflow that
    `max_wall_minutes` elapsed first. The deadline starts at activation, or
    at creation for a workflow without a recorded activation time. A fresh
    gate after expiry can start a watch for settlement again.
    For pending CI, wait in `wait_for_event()` while retaining the unacknowledged
    MERGE-source delivery. The connected hold renews that lease (#565). A
    settlement event prompts a fresh gate check with the approved head. A fresh
    successful gate reading immediately before merging remains mandatory.
  - **Transport:** `gh` (`pr view`, `pr checks`, `api --hostname`) and `glab api`, run with
    the environment of the operator who ran `robomate up`.
    The hub holds no forge token and makes no HTTP calls to the forge.
  - **Binding:** the gate reads only the hub's own repository or project, whose host and path
    are parsed once from `origin`; `--hostname` and every API path come from there, never from
    the change-request URL. GitLab: a URL is accepted only as
    `https://<host>/<project>/-/merge_requests/<iid>`: no userinfo, query, fragment,
    percent-encoding, or dot segment, and a port only if absent or 443; host and path segments
    compare case-insensitively. Anything else, including another host or project, is refused
    with -32004 before any `glab` call. An origin served over plain `http`, on another HTTPS
    port, or under a relative URL root is not supported; the gate then fails closed on every
    call. GitHub: a URL is accepted only as `https://<host>/<owner>/<repo>/pull/<n>` (one
    trailing slash allowed): no userinfo, query, fragment, percent-encoding, or backslash, and
    a port only if absent or 443; host and `owner/repo` compare case-insensitively. Anything
    else, including another host or repository, is refused with -32004 before any `gh` call.
    `pr view`, `pr checks` and every `api` call then use the canonical URL and `--hostname`
    built from the origin, never the caller's spelling. An origin served over plain `http`,
    on another HTTPS port, or naming no `owner/repo` is not supported; the gate then fails
    closed on every call. An origin that uses an SSH host alias binds to the alias host and
    refuses the real host's PR URLs; that failure is safe (fail closed).
  - **Pipelines:** every pipeline GitLab ran for the head SHA must pass, not only the MR's
    `head_pipeline`. The gate lists them with `pipelines?sha=<head>` (each pipeline's own
    status is a check) and reads `repository/commits/<head>/statuses` with `all` at its default,
    keyed by job name and pipeline, so a green job in one pipeline cannot hide a red one in
    another. Retrying a job or pipeline in place supersedes the earlier attempt; a new pipeline
    for the same SHA supersedes nothing, so an older failure still fails the gate. Branch
    pipelines are the supported configuration; a merged-results `head_pipeline`, whose SHA is
    not the head, reads as `no_checks`.
- **Merge:** the orchestrator merges with the forge CLI, bound to the approved SHA
  (`gh pr merge --match-head-commit …`; `glab mr merge --sha …` per the study §5).
  The orchestrator never uses auto-merge: a deferred merge could happen after its checks.
  The GitLab run path passes `--auto-merge=false` explicitly (M5 Step 4).
- **GitLab startup preflight:** prints one line per check: `glab` present and ≥ 1.36.0;
  authentication via `glab api --hostname <origin host> user`; project readable with developer
  access or more; unsupported settings; Auto DevOps; and "Pipelines must succeed".
  Unavailable CLI, auth, project, or version checks warn and allow startup, so restart does
  not depend on forge reachability. Auto DevOps on warns (the gate cannot report
  `no_workflows`); "Pipelines must succeed" off is a defense-in-depth note.
  The project's `web_url` must match `https://<origin host>/<origin path>` case-insensitively;
  a definite mismatch refuses startup because a relative URL root can select a different
  project ([#80](https://github.com/RoboNater/robomate/issues/80)).
- **Unsupported on GitLab:** startup refuses definite automatic server-side rebase,
  merge trains or merge-train enforcement, and merged-results pipelines, naming the settings
  to disable. Policy `merge_method=rebase` is also refused where the policy is known.
  These are permanent restrictions while the client-verified, SHA-bound merge invariant
  stands: they rewrite or test a different SHA. Project `ff` and `rebase_merge` (semi-linear)
  are supported, with client-side rebase to a fresh approved head; they are subject to
  squash compatibility. `check_merge_compatibility` implements that matrix for the run path:
  `default_on`/`default_off` allow policy `merge` and `squash`; `always` allows only `squash`;
  `never` allows only `merge`, for each of project `merge`, `rebase_merge`, and `ff`.
  The orchestrator supplies the squash flag explicitly. Live matrix verification and its
  run-path caller landed in M5 Step 4 (#75).
- **Preflight at submit (M2 Step 4):** `hub.submit` runs the policy-dependent forge checks
  from the hub's shared functions, strict: any base `refuse` (incl. Unsupported settings)
  refuses, as does any policy-check `refuse`. `allow_no_ci=true|false` runs no CI probe;
  `auto` probes (GitLab `.gitlab-ci.yml` on the default branch with the definite-404 rule;
  GitHub workflows) and refuses on non-404 failure naming `CI configuration`; a 404 only in
  the args is not absence. `CI configuration` is typed `pass` (present), `note` (absent/skip)
  or `refuse` (probe failed); `auto` resolves to bool for storage. GitHub runs no `glab`.
  A hub without origin refuses submit.
- **Guides:** one guide per role, forge-neutral ("open a change request with your forge CLI"),
  composed at serve time with a short forge appendix (`guides/forge/github.md`,
  `guides/forge/gitlab.md`) holding the forge CLI commands the roles need
  (change-request, review, and issue reads). No N×M guide copies.
  Composition is the default: the route appends the appendix for the hub's forge (`gitlab`
  gives `gitlab.md`, anything else `github.md`, matching gate selection), `?forge=` overrides
  it, and a missing appendix for the effective forge is a 404. Appendices are worker-only:
  they hold no merge commands, since no worker role merges. `orchestrator.md` instead
  composes with `guides/forge/orchestrator-<forge>.md`, carrying merge and merged-state
  read-back commands. GitHub merges with
  `gh pr merge <pr_url> --<merge_method> --match-head-commit <approved head>`,
  without local branch deletion, confirms the merged
  state and approved head, then deletes only the remote branch and verifies the
  ref through `gh api`, never a git transport; a cleanup
  failure does not turn a verified merge into a failed merge. GitLab keeps its server-side
  `--remove-source-branch` option. Worker appendices remain merge-free.
- **GitLab review comments:** through the Notes REST API via `glab api`
  (`POST projects/<project>/merge_requests/<iid>/notes`). Top-level notes are non-resolvable,
  so they can never become a `discussions_not_resolved` merge blocker. A note response carries
  an `id` but no `web_url`, so the reviewer builds `ReviewerResult.review_url` as
  `<MR URL>#note_<id>` and reads the note back by that `id` before reporting it.
- **Self-hosted:** base URL from origin; custom CA via the environment the CLIs already honor;
  the shared-account approval rule (PoC #37) applies unchanged.
- **Acceptance:** the operator's self-hosted GitLab with a CI runner, plus the GitHub sandbox.

---

## 11. Observability and token budget

- `robomate status`: one screen — repo, URL, forge, agents (role, harness, model, alive/listening),
  workflow phase and round, run ID and queue length, PR/MR and last gate result, close-out
  status, inbox count.
- `robomate log [--timeline] [--follow] [--tail N] [--notes]`: interleaved events, decisions, and results
  using closed-set labels. By default it never prints untrusted payload text (#20). `--follow` holds
  for new records using per-source ID watermarks taken in its first page's read snapshot, dropping
  rows already printed above that snapshot, so a record written during its initial catch-up is neither
  missed nor repeated. `--tail N` prints the last N matching records (1-500) in ascending order from
  one read snapshot without loading the full history; `--follow --tail N` prints those and then follows
  from that same snapshot, and `--tail` is refused with `--cursor` or `--limit`. The
  opt-in `--notes` adds only each `task_progress` note and task title at its record,
  rendered inert: literal/control-escaped, flattened to one line, visibly labelled as
  untrusted agent text, and capped at the default `status` note width of 160 columns with
  an explicit truncation marker. In `--json` they appear only in a separate, clearly named
  untrusted field, escaped, single-line and bounded the same way; raw note text is never
  printed. Question and answer text, decision keys and summaries/rationales, result
  bodies, withdrawal text, report prose and raw event payloads remain excluded even with
  `--notes`. This is the drill-down and the future dashboard's feed.
- `robomate report [run] [--hub HUB]`: operator-only draft or final report for the selected
  hub and run (§7.3).
- Summaries come from typed results and events, not from agent prose; `--notes` shows
  agent text only as labelled untrusted text.
- **Run identity:** every workflow gets a run ID and a manifest in `runs/<run_id>/manifest.json`
  in the hub's state directory (§4), written atomically when the run starts (as `active` or
  `queued`) and rewritten at its end, so a hub restart in between leaves valid JSON
  ([`docs/poc-lessons.md`](poc-lessons.md)). At start: robomate version and git revision,
  the revision's source path and tracked-changes flag, the served guides directory with how
  it was chosen and a digest of each served guide, `hub_id` and name, origin, forge, default
  branch, statement SHA-256 and source, policy, the profile of each agent that held a task,
  and the reported bridge source of every agent, the orchestrator included. At the end it
  adds the status, PR/MR URL,
  and approved and merged SHAs. The terminal report sits beside the manifest.
- **Accounting on by default** (#7); `call_log` retention bounded (#23), since hubs now live
  for days. `HUB_CALL_LOG_RETAIN_RUNS` (default 20) keeps the newest that many terminal
  (`done`, `abandoned`) workflows, ranked by durable insertion order (`workflow.rowid DESC`,
  #209); `HUB_CALL_LOG_RETAIN_DAYS` (default 30) drops rows of terminal workflows older than
  that many days and pre-workflow (`workflow_id IS NULL`) rows older than that many days. A
  terminal workflow's age comes from `MAX(call_log.finished)` for its rows, falling back to
  `COALESCE(workflow.delivery_verified_at, workflow.abandoned_at, workflow.created)` when it
  has none. Rows belonging to `active`, `paused`, `escalated`, or `queued` workflows are never
  pruned. Pruning runs once at hub startup and hourly from the sweeper on the hub's injected
  clock; schema v39 adds `idx_call_log_workflow_started ON call_log(workflow_id, started)` for
  per-run reports and pruning. `dev/bench-call-accounting.py` measures hub request latency
  (p50/p95/max) and SQLite lock errors with `HUB_CALL_ACCOUNTING=0` vs `1` at 4 workers
  heartbeating every 30 s plus bursty A2A/RPC calls and held streams. Synchronous per-row
  writes exceeded the plan's threshold (p95 added latency > 5 ms on the development host), so
  `CallAccounting.record` buffers rows in memory (attributing `workflow_id` from the hub's
  cached live-workflow ID, with a single-query fallback) and a writer thread flushes at 64
  rows or every 5 s, with synchronous flushes on terminal (`done`, `abandoned`) workflow
  transitions and hub shutdown; the buffer is bounded (1024 rows, synchronous backpressure).
  With that outcome the default 30 s benchmark measured off p50 18.946 ms / p95 30.886 ms /
  max 49.020 ms and on p50 22.183 ms / p95 33.584 ms / max 36.381 ms: added p50 3.237 ms,
  added p95 2.698 ms, zero SQLite lock errors.
- **Per-run report, baseline diff and setup timing (`scripts/hub-report.py`):** `--run-id
  <run_id>` resolves `workflow.id` from `workflow.run_id` (erroring clearly on an unknown id)
  and filters `call_log`, `task`, `event`, `decision`, and `gate_reading` to that workflow.
  The run's time window starts at `workflow.created` (or the previous run's end when later),
  so a queued run keeps pre-activation setup: `agent_checked_in` events with a NULL
  `workflow_id` inside that window are attributed to the run, and worker telemetry is
  filtered to that window or the run's `task_id` set; without `--run-id` the whole-hub
  single-run report is unchanged. Text, Markdown and JSON output add a per-tool table grouped
  by `boundary`, `actor` and `tool` (`calls`, `bytes_in`, `bytes_out`, `content_bytes`,
  `repeat_bytes`, `out/call`, `empty_outcomes` with the `timeout`/`null_event` share) and raw
  plus per-task/per-round normalized role totals. `--compare-baseline <path.json>` renders
  another report's per-role raw and normalized bytes beside the run's figures with percentage
  deltas, with extra `join` calls and `get_role_guide` calls between each extra join and the
  actor's next assignment-delivering `await_assignment` broken out separately when present.
  `--setup-timing` (with optional `--up-started <ISO-8601>` or `--up-log <path>`) records
  `robomate up`'s captured **stderr** `stage command started at` and `stage serving at` lines
  (or `hub.json`'s `started_at` when `--up-log` is omitted), `first_join`/`all_joined` (from
  `agent_checked_in` events at or before first assignment; `all_joined` is the latest earliest
  check-in among those agents, and a note reports when they are unavailable) and
  `work_submitted` from `hub.db` events, `first_task_created` from `task.created`, and first
  assignment delivery from the earliest run `call_log` row with `tool='await_assignment' AND
  outcome='assignment'`, cross-checked against worker telemetry's `assigned` timestamp; it
  reports segmented seconds from `up_started → serving`, `serving → all_joined`,
  `all_joined → first_assignment`, and the total `up_started → first_assignment`.
- Alice's bridge measures MCP request, response, content, and repeat bytes on its
  stdio stream, then sends compact rows to `hub.record_calls`. The hub records
  them as `boundary=mcp` with the orchestrator actor. The HTTP hub records its
  own A2A and guide rows; raw `/rpc` bytes are not counted in M1. This uses
  the existing `call_log` schema and wire version. A superseded bridge may
  flush measurements of completed calls; this does not reclaim the active
  orchestrator session.
- **Token levers (#22):** longer holds where the harness allows; minimal timeout payloads;
  compact `get_state`; guides fetched conditionally: the hub emits a quoted SHA-256
  `ETag` on `GET /guides/{role}.md` and answers a matching `If-None-Match` with
  `304 Not Modified` (empty body, recorded in `call_log` with outcome `unchanged`), and
  the bridge then returns `unchanged (<sha256>)` instead of re-delivering a guide it
  already delivered this session (`force=True` re-fetches in full, for example after
  compaction); paged orchestrator guide fetches download the guide once and serve
  pages 2..N from the bridge's session copy after validating its digest on page 1
  (#22 Step 4); smaller tool schemas: generated schema `title` annotations
  removed and descriptions tightened with no parameter, return-field, or
  constraint loss — `tools/list` fell from 24,266 to 19,537 array bytes
  (−19.5%; descriptions 8,517 → 7,589, −10.9%; `dev/measure-tool-catalog.py`,
  #1059); compact `get_state`: terminal tasks are trimmed by default
  (identity/outcome fields only) with `full=True` restoring stored
  summaries/results for restart/reconciliation — on the Step 1b multi-round
  replay, `get_state` content fell from 52,325 to 38,808 bytes over 6 calls
  (−25.8%); `wait_for_event`'s `{"event": null}` timeout shape is unchanged:
  Step 2's baseline put null-event content at ≤0.03% of Alice's content
  against a 5% trigger, so it is explicitly deferred (#1059);
  `on_done: release`. Baseline first, then a target: the post-lever per-role
  target from that replay (5 tasks, 2 rounds; raw MCP content bytes, and
  per-task/per-round normalized content) is alice 139,051 (27,810.2 per task,
  69,525.5 per round), bob 75,447 (25,149 per task, 37,723.5 per round), and
  charlie 71,123 (35,561.5 per task and per round), against pre-lever alice
  content of 152,050 on the same replay; the baseline evidence is
  [`m6-baseline-20261223.md`](evidence/m6-baseline-20261223.md), whose Step 5
  section records the same target. Acceptance runs report raw and normalized
  bytes against this target; an unexplained normalized regression over 15%
  above it is filed as a follow-up finding.

---

## 12. Security (MVP threat model)

Single operator. Loopback bind by default. Agents are untrusted as to role and authority.
The hub enforces roles, attributes every action, and accepts operator authority only
through the operator channel. Keeping the operator credential away from agents depends on
the harness sandbox; a harness run without one can read it, so such runs are trusted-only.
Denise is the separate interactive operator assistant of §5.1; her access is deliberately
different from the joined team's, and does not relax any worker or orchestrator rule below.
Identity and model metadata are self-declared (PoC §1).
Agents share the operator's forge identity; the hub's typed reviewer verdict remains the
approval record (PoC #37). The merge gate runs the forge CLI with that identity, so it reads
only the hub's own repository: a change-request URL, which arrives in untrusted worker
results, never chooses the host or project (§10). Remote-agent mode requires a trusted network path.

**Untrusted operator views.** The opt-in `--notes` timeline view (§11) renders agent
progress notes and task titles inert: literal/control-escaped, flattened to one line,
visibly labelled, and capped at the default status note width. In `--json` they appear
only in a separate untrusted field in that same escaped, single-line, truncated form. The
view is for the operator's reading only and never feeds summaries, reports, decisions or
agent context.

**Credentials.** The MVP model is one shared bearer token per hub plus the separate
operator credential beside the machine registry (§4, #128). Per-agent credentials stay a
non-goal (§1) and post-MVP (§16). Neither is ever written into a harness config.
- **Where the token lives:** a hub whose state is in `<worktree_root>/<hub>/state/` keeps its
  token in its own directory beside the state, `<worktree_root>/<hub>/token/token` (the
  directory mode 0700, the file 0600), not in `state/`, so a harness that sandboxes its MCP
  servers' reads can be granted the token alone, never `hub.db` or `runs/`. A legacy hub run
  in place (§4 Migration) keeps `token` in its state directory, `.robomate/token`, until
  the operator relocates it.
- **How a bridge reads it:** an explicit `ROBOMATE_TOKEN` or `ROBOMATE_TOKEN_FILE` comes
  first when supplied, for example on remote agents. Otherwise
  `robomate mcp` reads the token of the hub discovery selected (§4): it follows the
  checkout's binding, which holds no token, to the token file the binding names, either path
  above, and reads it on the agent's behalf; a legacy hub's checkout that was never bound
  reads `.robomate/token`.
- **The token-only grant** is a read grant on the `token/` directory of a relocated hub.
  For a legacy hub it is a read grant on the single file `.robomate/token`, never on
  `.robomate/`. A harness that can grant only directories cannot isolate a legacy hub's
  token; with such a harness the operator relocates the hub first, or the run is
  trusted-only.
- **Which grant a harness needs:** whether each harness runs MCP servers inside its sandbox,
  and so which read grant the bridge needs, is recorded per harness in M3 and checked by
  `robomate certify` (§9.3).

**Operator-only actions.** The orchestrator routes these to `ask_user` (§7.4), never to a
worker, and a worker whose task needs one returns `blocked` naming it (#132):
- starting or stopping hubs (`robomate up`, `robomate down`, `robomate down --all`),
  forgetting hubs (`robomate forget`), relocating a hub's state (`robomate relocate`), and
  launching agent harnesses;
- acting or speaking for the operator, or accepting work on the operator's behalf;
- changing the default branch outside the PR, or forge or repository settings;
- creating and removing robomate worktrees (the operator-only `hub.workspace`
  method via `robomate workspace <name>`, `robomate up --agents …` via the same
  manager after the hub identity is recorded, and `robomate clean`), and removing
  a hub's state. The hub's own worktree creation at `join` (§6) is not
  operator-only; it is the hub's action on every join without an explicit
  `HUB_WORKSPACE`.

Workers also never call the hub's `/rpc` route, change workflow status, or start or stop
agents (#132).

A worker's isolated smoke hub is not "starting a hub" in this sense, provided it meets every
condition in §4 (#145).

**Agent boundaries.**
- An agent never reads a hub's state or token directory (#132's "never read `.robomate/`"). The
  rule binds the agent and every tool it runs. It does not bind the agent's `robomate mcp`
  bridge, which reads the hub's token on the agent's behalf and names its token file in
  `whoami`; the bridge, not the agent, reads it.
- Joined agents reach the hub only through their configured robomate MCP tools.
  Importing robomate packages, calling the hub's HTTP or RPC routes, and running
  CLI commands that require the hub token are forbidden as substitutes. If a
  required tool is missing, the orchestrator reports it in the final message
  and ends the turn.
- Sandbox grants name the agent's worktree and needed subdirectories of the path printed
  by `git rev-parse --git-common-dir`, never the linked worktree's `.git` file. With the
  hub on the main checkout, that common directory is the main checkout's `.git` directory.
  Never grant the whole common directory or the hub's namespace
  `<worktree_root>/<hub>/` or its state directory (§6). The versioned Linux grants in
  [`user-guide.md`](user-guide.md#hub-token-controls-by-harness) describe each
  harness's token read controls. Denise's operator-authorized recovery access
  is governed by §5.1.

---

## 13. Implementation plan

Each milestone leaves robomate usable for real work, and from M1 on robomate is built with
itself.

| # | Milestone | Deliverable | Done when |
|---|---|---|---|
| M0 | Seed robomate | `RoboNater/robomate` created with the PoC files and this spec; `poc-spec.md` frozen; PoC acceptance scripts archived (Appendix B); robo-agents #57 exported to `docs/poc-lessons.md`; Python distribution renamed `robomate`; roadmap issue, a minor-nits issue, and one issue per carried item (Appendix A) opened; robo-agents archived with a pointer to robomate | CI green in robomate; the roadmap lists M1–M6 with the carried issues attached; robo-agents is read-only |
| M1 | Standalone hub + `robomate` CLI | `robomate up/down/status/ls`, `.robomate/` layout, registry, port reuse; orchestrator JSON-RPC route; `robomate mcp` bridge for all roles (existing tool names) with heartbeat and discovery; accounting on (#7); fix flaky tests (#6) | A real run completes with the hub from `robomate up`, and the orchestrator's session is restarted mid-run without disturbing workers |
| Pre-M2 | Checkout-scoped hubs: identity, discovery, lifecycle | The checkout owns its hub, bare-repository layouts included; hub names; per-hub registry entries, `up.lock`, and port; discovery without silent attach and an explicit hub selector for the CLI; legacy hubs keep their state (§4). State stays in the checkout's `.robomate/`, reached through one resolver | Two hubs from two linked worktrees of one repository run at once with distinct names, state, and ports, and `robomate ls` shows both; stopping one leaves the other running; `down` and `status` in a checkout with no hub refuse and list both; a hub created before the change starts with its old state; the standard run path is unchanged |
| M7 | Denise: interactive doctor agent | Run-specific `agent-launcher.py doctor` command from `start-run.py`; harness/model/effort inheritance and overrides; short run-specific context with robomate and target-repository references; local guide, selected-run repair access and operator authority rules (§5.1); hub-independent recovery reports | The operator starts Denise only when needed, with no hand-assembled briefing, on Bash and native PowerShell. Diagnosis works with the hub down and with a separate target repository. Recorded acceptance covers a stopped hub, an agent returned to the shell, an attached/orphan predecessor, a pending question or pause, and preservation of uncommitted work. Normal team launch and orchestration remain usable |
| M2 | Join, worktrees, work intake | `join`/`whoami`, standing roles, takeover + task reattach; hub state and token moved to `<worktree_root>/<hub>/` with checkout bindings (§4, §12); worktree manager (§6): generated worktrees per `(hub, agent)` for every agent, locks, `robomate/<hub>/<agent>/<label>` branches; configuration layers (§4); `robomate submit`, queue, `get_statement` (#8, #9); `guides/orchestrator.md` served; `robomate workspace`, `robomate clean`, and hub selection for each; the agent boundaries and operator-only steps of §12 | On Claude Code + Codex: `robomate up`, three one-line joins, `robomate submit`, merged PR. Denise keeps her separate context, profile and reports (§5.1). The same again from a second worktree's hub while the first runs |
| M3 | Harness breadth | `robomate install` (both scopes), harness profiles, `robomate certify`, `docs/harnesses.md`; supervisor/nudge path; per-harness record of the bridge's read grant (§12) | OpenCode and AntiGravity certified; Cline attempted and recorded; Devin CLI certified, or attempted and recorded; Devin Desktop (Devin Local) attempted via `join` and recorded; one real run with a non-Claude orchestrator |
| M4 | Close-out and resilience | per-agent closeout report models, durable bounded collection before release (#215), `closeout` task role, `CloseoutResult` + validator, `done` check, run report + `robomate report` with a retrospective appendix, status headline counts, `robomate abandon` with terminal retrospective exports, hub-only team reporting (#357), repo settings (`nits_issue`, `followup_label`, `closeout_steps`); `ask_user` inbox with `robomate inbox/answer`; resume (§7.5, #18 reduced, #19); `robomate log --timeline` (#20) | Scripted tests: all-three, crashed-worker and abandoned collections agree across status, the online report and offline artifacts after restart, with explicit missing reasons; report retries, identity/size/credential validation and pause-aware expiry; `done` refused with an unmerged PR and with no completed close-out; a `CloseoutResult` missing a pending finding, a URL, a `none` reason, or a step is rejected; the report lists every finding with its disposition; kill/restart of the hub, a worker, and the orchestrator each resume without duplicate actions; simulated standby loses no one. One real run on robomate itself ends with its follow-ups filed and any used counter claim closed out in the reservations issue, with no operator chat |
| M5 | GitLab | Forge detection, `GitLabGate` via `glab api`, forge appendix guides, preflight for unsupported settings | A multi-round run with a changes-requested round and a stale-base rebase merges on the self-hosted GitLab |
| M6 | Token budget + MVP acceptance | Baseline from accounting; #22 levers; retention (#23) | Two acceptance runs (GitHub, GitLab), mixed certified harnesses, each with a changes-requested round, one component restart, and two queued statements; per-run bytes by role reported against the baseline; setup from `robomate up` to first assignment timed |

**Order:** M1, M5, pre-M2, then **M2 and M7 in parallel**, followed by M3, M4 and M6.
Existing milestone numbers stay fixed. M2 Step 11 retires the prepared launch
path after M7 demonstrates the supported doctor entry. Step-by-step history and
acceptance evidence are in the [M2 plan](development/implementation-plan-mvp-m2.md),
[M7 plan](development/implementation-plan-mvp-m7-denise.md) and
[M7 operator evidence](evidence/m7-20261127.md#guidance-for-248).
Roadmap #2 tracks delivery and dependencies.

**Checkout scope (#54)** is delivered in three steps, so that nothing ships which M2 would
have to undo:
- **Pre-M2 (#147):** ownership, hub names, discovery, per-hub lifecycle, and migration (§4) for
  state that is still in the checkout.
- **M2:** the state location and bindings (§4), generated and locked worktrees, branches,
  and cleanup (§6), configuration layers (§4), the token under bindings (§12), and the
  rest of §12's operator-only steps and agent boundaries. The smoke-hub rule (§4) is
  delivered by #145 for today's state (registry, operator credential, and explicit hub
  selection); M2 adds the configuration-layer and worktree-root overrides.
- **M3:** the per-harness record of the bridge's read grant (§12), checked by
  `robomate certify`.

**Landed early from M4:** the `ask_user` inbox with `robomate inbox` and `robomate answer`
(#129, #130), and the hub's escalation guard (#132), all after #99, in which a run was
escalated and resumed without an operator answer.

**Dependencies.** GitHub and GitLab use forge-neutral role guides with a
forge-specific appendix. `robomate up` runs GitLab startup checks, and
`robomate submit` enforces the forge's policy checks. M3 certification uses
M2's join and workspace support. M4 also depends on M2.

The optional launcher preserves Denise's separate context, isolated profile,
repair access and local reports from the run manifest. Her consultation
remains available while the selected hub is stopped (§5.1).

---

## 14. Decisions (locked)

| Decision | Choice |
|---|---|
| Unit of work | One run = one PR/MR; sequential runs via queue; carried context = previous run summary only |
| Hub scope | One hub per checkout (main checkout or linked worktree), own name, state, and port; registry + `robomate ls`/`robomate status` to tell them apart; no silent attach. Reason: a git worktree should be an isolated enough place for a team of agents to work, so parallel lines of work in one repository need separate worktrees, not full clones (#54) |
| Forge operations | Agents run `gh`/`glab` directly; hub gate reads facts only; orchestrator merges bound to the approved SHA |
| Merge branch deletion | Orchestrator merges from its detached worktree, verifies merged state, then deletes only the remote GitHub branch; GitLab keeps server-side source deletion. Operator-only `robomate clean` removes that hub's agent worktrees and deletes its local agent branches by default; `--safe` keeps worktrees with uncommitted or unpublished work and branches without merge proof (§6) |
| Workspaces | Generated worktree per joined agent (orchestrator included) at `<worktree_root>/<hub>/<agent>/`, outside every checkout, beside the hub's state; locked while in use; the owning checkout is never a workspace; clone fallback for other host/OS. Reason: state must survive `git worktree remove` of the owning checkout, and stable paths let harnesses resume sessions (#54) |
| Operator assistant | Denise uses a separate consultation directory, local guide and operator-authorized recovery access (§5.1); she is outside join, team workspaces and the assignment queue |
| Harness/model/role | Any certified harness, any model and effort, any role; tiers from `robomate certify` |
| Forges | GitHub and GitLab (incl. self-hosted) |
| Instruction delivery | Tool descriptions, join response, served guides for the joined team; local guide and generated context for Denise (§5.1); no harness-specific skill required |
| Close-out | Hub-built `closeout` task with a validated typed result; `done` requires merge state per `deliver` and a completed close-out; run report replaces reading agent chat; `robomate abandon` is the operator's no-delivery exit. No general obligation ledger in the MVP |
| Post-run review | Operator launcher scripts, not a hub workflow (§7.6): `agent-launcher.py post-run` / `ask post-run` and `start-run.py` `post_run_mode` (default `off`); report-only and hub-free, with the reviewer's harness session persisted in that harness's own store since #913/PR #930 so `ask post-run` can reopen it |
| Default `reviewer_harness_differs` | Keep `true`: an independent harness is the useful default for single-operator dogfooding. Set `role_policy.reviewer_harness_differs = false` in configuration or per run when both roles need the same harness (M2 Step 2, #239) |
| Orchestrator mode | Interactive or headless; both supported via the inbox |
| Users | Single operator; per-hub shared token plus the operator credential; loopback default |
| Dependency licensing | Direct dependencies must be permissively licensed; the goal covers the entire resolved tree. Exceptions need owner approval. Authoritative policy: [dependency-licenses.md](dependency-licenses.md) (#191) |
| Name | `robomate` for repository, distribution, CLI, MCP server, and skill; no shipped short alias |

---

## 15. Open decisions

| Decision | Options | Settle by |
|---|---|---|
| Certification bar | cycles / duration / pass rate over N attempts | M3 |

(The tool-surface row was settled in M6 Step 5 (#1059): one static, trimmed
catalog — see §8. Step 2's baseline did not trigger the per-role
`notifications/tools/list_changed` projection exception.)

---

## 16. Later (post-MVP)

- **Forge pass-through tool:** the hub provides an authenticated `gh`/`glab` wrapper that
  passes all arguments through and returns full output — central auth and audit without
  giving up agent-driven discovery.
- **One local router:** a single `robomate` service on one port hosting several hubs by path or
  ID; the MVP registry already provides discovery.
- **Dashboard:** runs, agents, inbox, and timeline; then epics/stories backed by forge issues,
  milestones, and labels (not a separate ticket store), with assignment to available agents.
- **Lead / PM agent** (robo-agents #44): sequencing, reservations, collision detection, status
  and recommendations.
- Multiple users; per-agent credentials; TLS; cloud harnesses (Devin Cloud, RooMote).
- Concurrent workflows per hub; multiple reviewers per run; non-PR deliverables
  (robo-agents #102).
- A general obligation ledger (robo-agents #100): owed work beyond findings and configured
  steps, with operator-approved waivers — if the close-out task proves insufficient.
- Multi-machine hardening (robo-agents #127); log-analysis tooling (robo-agents #115);
  call-accounting reconciliation (robo-agents #96); background/service mode.

---

## Appendix A — robo-agents open issues: what carries into robomate

Issues are not migrated wholesale. "Carry" means open a new robomate issue under the
milestone shown, linking the robo-agents original for history.

| robo-agents issue | In robomate |
|---|---|
| #2 Roadmap | Replaced by a new roadmap issue (M0) |
| #57 Lessons learned | Exported to `docs/poc-lessons.md` (M0); cited throughout this spec |
| #110 Minor nits | Replaced by a new minor-nits issue, configured as robomate's `nits_issue` |
| #148 Flaky async tests | Carry → M1 |
| #119 Accounting on by default | Carry → M1 |
| #113 Short kickoff prompts | Carry → M2 (core) |
| #143 Statement of work verbatim | Carry → M2 (core) |
| #106 Work-file size cap | Folded into M2 as the `robomate submit` cap |
| #84 Codex hides tools with extra `--add-dir` | Carry → M3 re-test; worktrees likely make the git common directory grant necessary |
| #112 Wait defaults ≤ 100 s | Carry, reshaped → M3: holds per harness profile, each tested against its limit |
| #61 Endurance leftover rows | Folded into `robomate certify` (M3): fail fast on leftover state |
| #114 `done` with PR unmerged | Carry → M4 (`done` check) |
| #91 Close-out drops unaddressed findings | Carry → M4 (close-out task) |
| #117 Roadmap obligations | Carry → M4 (`closeout_steps`) |
| #107 One PR per run / work label | M4 enforces one PR/MR through the durable binding and reuses the stored branch label |
| #31 Resume reconciliation | Carry → M4, reduced per §7.5 |
| #131 Standby/resume | Carry → M4 |
| #121 Timeline | Carry → M4 as `robomate log --timeline` |
| #124 GitLab plan | Carry → M5, updated to this spec (`glab api` gate, forge appendix guides); the feasibility study comes with the seed files |
| #92 Reduce MCP context cost | Carry → M6 |
| #94 `call_log` retention | Carry → M6 |
| #100 Owed work beyond findings | Partly covered by M4; the general ledger is in §16 |
| #103, #105, #108, #135 | Not carried: superseded by `robomate up`, join, `robomate submit`, and the clone fallback (M2) |
| #82 Skill namespacing / project install | Not carried: superseded by `robomate install` (M3) |
| #99 Real measurement run | Not carried: M1–M6 dogfooding with accounting on replaces it |
| #87, #88, #89, #90 Step 6 verifier items | Not carried: PoC archive |
| #17 `CancellableStdout` parse | Not carried: likely moot once the hub no longer serves stdio |
| #44, #96, #102, #115, #127 | Not carried now; listed in §16, re-filed when picked up |
| #97 `X-Hub-Agent` self-claim | Not carried: bridge sessions are bound to a join; re-file if the gap remains after M2 |

## Appendix B — PoC artifacts

| Artifact | Fate |
|---|---|
| `docs/poc-spec.md`, PoC evidence, plans for Steps 6/7 | Frozen; historical record |
| `scripts/step5*`, `step6*`, `step7*`, `launch-step*`, `verify-step*`, `run-step6-disturbances.py`, their tests | Move to `scripts/poc/`; not maintained; tests moved out of the default CI run |
| Prepared run generators, bootstrap, archive command, launchers, generated scripts and harness templates | Retired in M2 Step 11. Use `robomate workspace`, `robomate submit` and the optional `scripts/start-run.py` and `scripts/agent-launcher.py` tooling. |
| `dev/fakes/mock-alice.py`, `mock-worker.py` | Kept; become the engine of `robomate certify` and the scripted E2E tests |
| PoC Claude Code supervisor | Historical alongside the PoC scripts. |
| `scripts/hub-report.py` | Folded into `robomate log` / `robomate status` |
| `skills/alice-orchestrator` | Content served as forge-neutral `guides/orchestrator.md` with orchestrator-only forge appendix (M2 Step 2, #239); the skill points to `join`. |
| `skills/alice-relay`, `docs/historical/poc/notes/relay-trial-*` | Archived |
| Prepared worker skill and team prompt files | Retired. Join and `get_role_guide` supply the team's instructions. Denise retains her local guide and startup context. |
| `docs/user-guide.md` | Rewritten around `robomate` (M2, M3) |
| `packages/worker_mcp` | Becomes `robomate mcp` |
