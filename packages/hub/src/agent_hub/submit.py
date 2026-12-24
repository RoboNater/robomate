"""`robomate submit` intake: policy defaults, forge preflight, queue and event (M2 Step 4, #241)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_hub_common import MAX_STATEMENT_BYTES, WorkflowPolicy, load_config_layers
from pydantic import ValidationError

from .forge_preflight import (
    GhRunner,
    github_policy_checks,
    gitlab_policy_checks,
    gitlab_preflight,
    run_gh,
)
from .gitlab_gate import GlabRunner, run_glab
from .signals import Stopped, wait_or_stop
from .store import ConflictError, HubStore, PayloadTooLargeError


def _allow_no_ci_str(value: Any) -> str:
    """Normalize a policy `allow_no_ci` (bool or `"auto"`) to the preflight string."""

    if isinstance(value, bool):
        return "true" if value else "false"
    if value == "auto":
        return "auto"
    raise ValueError("invalid allow_no_ci; set it to auto, true, or false before submitting")


def _apply_policy_override(base: dict[str, Any], key: str, value: Any) -> None:
    """Apply one `--policy k=v` override to a policy dict, nesting dotted keys."""

    parts = key.split(".")
    # Strip a leading `policy.` prefix: `--policy policy.max_review_rounds=5`.
    if parts and parts[0] == "policy":
        parts = parts[1:]
    if not parts or not all(part.strip() for part in parts):
        raise ValueError(f"invalid --policy key {key!r}")
    # Bare role_policy keys nest under `role_policy`.
    role_keys = {
        "reviewer_harness_differs",
        "reviewer_provider_differs",
        "implementer_capabilities",
        "reviewer_capabilities",
    }
    if len(parts) == 1 and parts[0] in role_keys:
        parts = ["role_policy", parts[0]]
    # `policy.role_policy.x` after stripping `policy.` becomes `role_policy.x`; good.
    target: dict[str, Any] = base
    for part in parts[:-1]:
        existing = target.get(part)
        if existing is None:
            existing = {}
            target[part] = existing
        if not isinstance(existing, dict):
            raise ValueError(f"invalid --policy key {key!r}: {part!r} is not a table")
        target = existing
    target[parts[-1]] = value


def _resolve_policy(
    resolved_policy: WorkflowPolicy, overrides: dict[str, Any] | None
) -> dict[str, Any]:
    """Merge configuration-layer defaults with `--policy` overrides and validate."""

    base: dict[str, Any] = resolved_policy.model_dump(mode="json")
    # #924: a derived stall_action_after_min (in neither the layers nor the
    # overrides) must re-derive from the final stall_after_min, not ride
    # along from the resolved default and fail or freeze. An explicit
    # action from either source is kept and validated as supplied.
    action_explicit = "stall_action_after_min" in resolved_policy.model_fields_set
    if overrides:
        for key, value in overrides.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("policy override keys must be non-empty strings")
            stripped = key.strip()
            parts = [part.strip() for part in stripped.split(".")]
            if parts[:1] == ["policy"]:
                parts = parts[1:]
            if parts == ["stall_action_after_min"]:
                action_explicit = True
            _apply_policy_override(base, stripped, value)
    if not action_explicit:
        base.pop("stall_action_after_min", None)
    try:
        validated = WorkflowPolicy.model_validate(base)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(item) for item in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        raise ValueError(f"invalid workflow policy: {details}") from exc
    return validated.model_dump(mode="json")


async def submit_statement(
    store: HubStore,
    hub_info: Any,
    statement: str,
    policy_overrides: dict[str, Any] | None,
    source: str,
    *,
    glab_runner: GlabRunner | None = None,
    gh_runner: GhRunner | None = None,
) -> dict[str, Any]:
    """Queue one statement of work and emit `work_submitted` (M2 Step 4).

    - Stores bytes verbatim with SHA-256 (size-capped so `get_statement` fits
      one 16 KiB part); over-cap raises `PayloadTooLargeError` with the cap
      and remedy, and queues nothing.
    - Resolves policy from configuration layers plus `--policy` overrides;
      `submit` without overrides takes the repository layer (e.g.
      `max_review_rounds`).
    - Runs policy-dependent forge checks from the hub's shared functions;
      strict refuse on any base refuse (incl. Unsupported settings); typed CI
      `pass`/`note`/`refuse` (explicit skips probe, auto non-404 refuses naming
      the check, 404-only-in-args is not absence); GitHub runs no glab.
    - Hub without origin refuses; `allow_no_ci="auto"` resolves to bool for
      storage (merge gate expects bool).
    """

    if not isinstance(statement, str) or not statement.strip():
        raise ValueError(
            "statement must not be empty; supply the work description or issue reference to "
            "robomate submit"
        )
    data = statement.encode("utf-8")
    if len(data) > MAX_STATEMENT_BYTES:
        raise PayloadTooLargeError(
            f"statement is {len(data)} bytes; maximum is {MAX_STATEMENT_BYTES} bytes "
            "so it fits in one 16 KiB message part with its envelope. Shorten the "
            "statement, or put the detail in an issue and submit that instead."
        )
    info = dict(hub_info or {})
    origin = str(info.get("origin") or "").strip()
    if not origin:
        raise ConflictError(
            "hub has no origin recorded; restart with `robomate up` which records origin "
            "(submit cannot bind the forge gate without it)"
        )
    forge = str(info.get("forge") or "github")
    # Policy defaults from layers; hub config + repository + user, first match wins.
    try:
        state_dir = store._state_dir()
    except Exception:
        state_dir = store.path.parent
    common_raw = info.get("git_common_dir")
    common_dir = Path(str(common_raw)) if common_raw else None
    try:
        layers = load_config_layers(
            hub_config=state_dir / "config.toml",
            git_common_dir=common_dir,
        )
    except Exception as exc:
        raise ValueError(f"invalid configuration: {exc}") from exc
    try:
        merged = _resolve_policy(layers.policy, policy_overrides)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    merge_method = str(merged.get("merge_method") or "squash")
    try:
        allow_no_ci_input = _allow_no_ci_str(merged.get("allow_no_ci", False))
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    # Forge preflight (strict): any `refuse` in base or policy checks refuses.
    # Runners resolve here (not in defaults) so tests can monkeypatch them (r1-4).
    resolved_glab: GlabRunner = glab_runner if glab_runner is not None else run_glab
    resolved_gh: GhRunner = gh_runner if gh_runner is not None else run_gh

    async def preflight() -> str | None:
        """Run the forge checks and return the CI configuration status, if read."""

        if forge == "gitlab":
            base_checks = await gitlab_preflight(origin, runner=resolved_glab)
            for check in base_checks:
                if check.status == "refuse":
                    raise ConflictError(f"{check.name}: {check.detail}")
            policy_checks = await gitlab_policy_checks(
                origin,
                merge_method=merge_method,
                allow_no_ci=allow_no_ci_input,
                runner=resolved_glab,
            )
        else:
            policy_checks = await github_policy_checks(
                origin,
                merge_method=merge_method,
                allow_no_ci=allow_no_ci_input,
                runner=resolved_gh,
            )
        for check in policy_checks:
            if check.status == "refuse":
                raise ConflictError(f"{check.name}: {check.detail}")
        for check in policy_checks:
            if check.name == "CI configuration":
                return check.status
        return None

    # The checks can run for tens of seconds per forge call; a stop during them
    # must end the request inside the server's grace period, and nothing is
    # queued until they pass, so an interrupted submit reports no queued work
    # (#764).
    ci_status = await wait_or_stop(store.signals, preflight())
    if isinstance(ci_status, Stopped):
        raise ConflictError(
            "the hub is shutting down before the forge preflight finished; "
            "the statement was not queued. Retry robomate submit once the operator restarts the hub"
        )
    # Resolve `auto` to bool for storage (typed status, not detail text).
    if allow_no_ci_input == "auto":
        if ci_status == "pass":
            resolved_allow_no_ci = False
        elif ci_status == "note":
            resolved_allow_no_ci = True
        elif ci_status is None:
            # Local origin (no slug, no checks): no CI to gate on.
            resolved_allow_no_ci = True
        else:
            # `refuse` already raised above; unreachable.
            raise ConflictError("CI configuration probe failed")
    else:
        resolved_allow_no_ci = allow_no_ci_input == "true"
    final_policy = dict(merged)
    final_policy["allow_no_ci"] = resolved_allow_no_ci
    try:
        WorkflowPolicy.model_validate(final_policy)
    except ValidationError as exc:
        raise ValueError(f"invalid resolved workflow policy: {exc}") from exc
    submit_source = (
        f"submit:{source}" if source and not source.startswith("submit:") else (source or "submit")
    )
    # `work_submitted` is emitted in the same transaction as the queued run (r1-5).
    workflow_id = store.start_workflow(
        statement,
        policy=final_policy,
        source=submit_source,
        force_queued=True,
        emit_work_submitted=True,
    )
    # Read back run identity from the created row (#291 r2-2): the row was
    # just written in this process, so it must exist; no empty-string fallback.
    workflow = store.get_workflow(workflow_id)
    return {
        "workflow_id": workflow_id,
        "run_id": workflow["run_id"],
        "statement_sha256": workflow["statement_sha256"],
        "status": workflow["status"],
    }
