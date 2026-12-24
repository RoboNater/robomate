"""Constants and metadata keys used across hub and worker packages."""

import re
from enum import StrEnum

# A profile field the adapter was not told is recorded as this, never guessed
# (spec §4.3), so Alice can tell "not reported" apart from a real value.
UNKNOWN = "unknown"

# Full-length git object name, as published by the forge (#647 keeps this and
# `UNKNOWN` free of pydantic so `import robomate.cli` stays light).
SHA_HEX_40_RE = re.compile(r"^[0-9a-fA-F]{40}$")

# Operational payload limits from spec §3. They are byte limits, not character
# limits, so non-ASCII text cannot bypass them through UTF-8 expansion.
MAX_MESSAGE_PART_BYTES = 16 * 1024
MAX_TYPED_RESULT_BYTES = 32 * 1024

# Statement of work cap for `robomate submit` (mvp-spec §7.1, #10, #241).
# Workers read the statement with `get_statement(sha)` over A2A, so one
# statement must fit in one 16 KiB message part with its envelope: the A2A
# TextPart JSON (`{"kind":"text","text":...}`), message metadata
# (`statement_sha256`, `kind`) and JSON escaping of quotes/newlines. 12 KiB
# leaves 4 KiB headroom for that envelope and worst-case escaping, while
# remaining large enough for a statement (typical issue text is a few KB).
# The error states the cap and what to do instead (shorten, or put detail in
# an issue and submit that).
MAX_STATEMENT_BYTES = 12 * 1024

# #12 / #559: fallback for unknown clients and interactive Claude (120 s
# background threshold). Measured long profiles live in waits.py.
MAX_HOLD_DEFAULT_S = 100

AGENT_HEADER = "X-Hub-Agent"


class MetaKeys(StrEnum):
    """Hub-specific metadata keys namespaced with `hub.` (spec §4.0)."""

    KIND = "hub.kind"
    AGENT = "hub.agent"
    CAPABILITIES = "hub.capabilities"
    HARNESS = "hub.harness"
    HARNESS_SOURCE = "hub.harness_source"
    HARNESS_MODE = "hub.harness_mode"
    HARNESS_VERSION = "hub.harness_version"
    WAIT_ADVERTISEMENT = "hub.wait_advertisement"
    WAIT_PROFILE = "hub.wait_profile"
    BRIDGE_VERSION = "hub.bridge_version"
    BRIDGE_SOURCE = "hub.bridge_source"
    RESULT_SCHEMA_SHA256 = "hub.result_schema_sha256"
    BRIDGE_COMPATIBILITY = "hub.bridge_compatibility"
    PROVIDER = "hub.provider"
    MODEL = "hub.model"
    MODEL_SOURCE = "hub.model_source"
    DECLARED_MODEL = "hub.declared_model"
    EFFORT = "hub.effort"
    EFFORT_SOURCE = "hub.effort_source"
    STANDING_ROLE = "hub.standing_role"
    TAKEOVER = "hub.takeover"
    REATTACHED_TASK = "hub.reattached_task"
    WORKSPACE_ID = "hub.workspace_id"
    WORKSPACE_PATH = "hub.workspace_path"
    WORKSPACE_KIND = "hub.workspace_kind"
    WORKSPACE_EXPLICIT = "hub.workspace_explicit"
    JOIN_ROUTE = "hub.join_route"
    ADOPT_WORKSPACE = "hub.adopt_workspace"
    ADOPTED_GIT_COMMON_DIR = "hub.adopted_git_common_dir"
    ADOPTED_ORIGIN = "hub.adopted_origin"
    ADOPTED_BRANCH = "hub.adopted_branch"
    ADOPTED_HEAD_SHA = "hub.adopted_head_sha"
    ADOPTED_DIRTY = "hub.adopted_dirty"
    START_FROM = "hub.start_from"
    SETUP = "hub.setup"
    STATUS = "hub.status"
    TIMEOUT = "hub.timeout"
    TIMEOUT_S = "hub.timeout_s"
    RETRY_AS_MESSAGE_ID = "hub.retry_as_message_id"
    RELEASE = "hub.release"
    RESULT = "hub.result"
    ROLE = "hub.role"
    TITLE = "hub.title"
    ASSIGNEE = "hub.assignee"
    LEASE_EXPIRES = "hub.lease_expires"
    PR_HEAD_SHA = "hub.pr_head_sha"
    ARTIFACTS = "hub.artifacts"
    STATE = "hub.state"
    SENDER = "hub.sender"
    TS = "hub.ts"
    SCHEMA_VERSION = "hub.schema_version"
    OPERATION_ID = "hub.operation_id"
    WORKER_INSTANCE_ID = "hub.worker_instance_id"
    CURRENT_TASK_ID = "hub.current_task_id"
    ACCEPTED = "hub.accepted"
    DETACH = "hub.detach"
    RUN_ID = "hub.run_id"
    STATEMENT_SHA256 = "hub.statement_sha256"
    BRANCH = "hub.branch"
    ALREADY_HELD = "hub.already_held"
    CLOSEOUT_CONTEXT = "hub.closeout_context"
    CLOSEOUT_REQUESTED = "hub.closeout_requested"
    CLOSEOUT_DEADLINE = "hub.closeout_deadline"


# Assignment metadata is classified here for the end-to-end contract guard.
# Keys in the internal set are deliberately not passed to workers.
WORKER_ASSIGNMENT_FIELDS = {
    MetaKeys.ROLE: "role",
    MetaKeys.TITLE: "title",
    MetaKeys.PR_HEAD_SHA: "pr_head_sha",
    MetaKeys.RUN_ID: "run_id",
    MetaKeys.STATEMENT_SHA256: "statement_sha256",
    MetaKeys.BRANCH: "branch",
    MetaKeys.START_FROM: "start_from",
    MetaKeys.ALREADY_HELD: "already_held",
    MetaKeys.CLOSEOUT_CONTEXT: "closeout_context",
}
INTERNAL_ASSIGNMENT_KEYS = frozenset(
    {
        MetaKeys.KIND,
        MetaKeys.ASSIGNEE,
        MetaKeys.LEASE_EXPIRES,
        MetaKeys.RESULT,
    }
)
