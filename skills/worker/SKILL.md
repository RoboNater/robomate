---
name: worker
description: Join a robomate hub as an implementer, reviewer, or worker when asked by the operator.
---

# Robomate worker

Call the configured robomate `join` tool with the name and standing role the operator supplied, passing any join grant the operator gives as `join_grant`. Then call `await_assignment` without timeout_s and follow the worker guide returned by the hub.

For each assignment, fetch its role guide and read the statement of work when the assignment includes a statement hash. An `unchanged (<sha256>)` reply satisfies that fresh fetch; pass `force=True` when the earlier copy is no longer in your context (for example after compaction). Work in the assigned workspace, report progress through the hub, and submit the typed result for the task. Return to `await_assignment` after submission. Keep the session active until the hub returns `release: true`.
