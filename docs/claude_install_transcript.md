No repo directories need to be on PATH. The catch is
  that a scripted run uses robomate code from two places, so the checkout and the
  installed tool need to stay on the same commit.
 
  What runs from where (checked in the code):
 
  ┌─────────────────────────┬──────────────────────────────────┬──────────────┐
  │          Piece          │            Comes from            │  Needs the   │
  │                         │                                  │    repo?     │
  ├─────────────────────────┼──────────────────────────────────┼──────────────┤
  │ robomate … commands you │                                  │ No. The tool │
  │  type (up, status,      │ The installed tool on PATH       │  includes    │
  │ install, uninstall, …)  │                                  │ the guides   │
  │                         │                                  │ and skills.  │
  ├─────────────────────────┼──────────────────────────────────┼──────────────┤
  │ Each agent's MCP bridge │ Whatever robomate is on the      │              │
  │  (robomate mcp          │ harness's PATH, normally the     │ No           │
  │ --harness …)            │ installed tool                   │              │
  ├─────────────────────────┼──────────────────────────────────┼──────────────┤
  │ start-run.py,           │ scripts/ in a checkout, run with │              │
  │ agent-launcher.py,      │  uv run --locked --project       │ Yes          │
  │ view-agent-log.py       │ <checkout> python                │              │
  │                         │ <checkout>/scripts/…             │              │
  ├─────────────────────────┼──────────────────────────────────┼──────────────┤
  │                         │ The checkout's own environment.  │              │
  │ The hub that            │ start-run.py runs python -m      │ Yes          │
  │ start-run.py starts     │ robomate up with the checkout's  │              │
  │                         │ Python, not the installed tool.  │              │
  └─────────────────────────┴──────────────────────────────────┴──────────────┘
 
  That last row explains two things in the post-run reports:
  - The run manifest's git_revision is the checkout's HEAD.
  - The hub served guides from the "prep checkout" / active-install folder.
 
  So during a scripted run, the hub and the guides come from the checkout, and the
  agents' bridges come from the installed tool. The hub warns about a bridge
  version mismatch, but only by package version string. If that string doesn't
  change between commits, two different commits wouldn't be flagged. That's why
  they need to stay on the same commit.
 
  Suggested layout for a new system:
  ~/robomate/            one checkout, used only to run the scripts (your "prep"
  checkout)
  ~/rbm-runs/
    configs/*.toml       run configs
<lane>/              run_dir; start-run clones the target repo and creates the
  worktrees here
  - run_dir must be outside the robomate checkout; start-run refuses otherwise.
  - If you also work on robomate itself, keep that clone separate. Whichever
    checkout you run start-run.py from is the code the hub runs and the guides it
    serves.
 
  PATH: only uv's tool bin directory (uv tool update-shell).
  - Don't also add the checkout's .venv/bin (or .venv\Scripts), or harnesses could
    pick up a different robomate.
  - The scripts never need to be on PATH. A shell alias for the long uv run …
    start-run.py line is just a convenience.