"""The A2A JSON-RPC surface workers speak (spec §4.1).

Workers are A2A clients, so every pull-model intent has to ride on a standard
method. `message/send` carries the intents that return immediately; the two
that wait — get an assignment, ask Alice a question — use `message/stream`, and
the hub holds the SSE response open until the answer exists or the bounded
deadline passes. `tasks/get` and `tasks/cancel` are there for debugging.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import asdict, dataclass, replace
from dataclasses import field as dataclass_field
from typing import Any
from uuid import uuid4

from a2a.types import (
    Artifact,
    CancelTaskRequest,
    GetTaskRequest,
    InternalError,
    InvalidParamsError,
    InvalidRequestError,
    JSONParseError,
    JSONRPCError,
    JSONRPCErrorResponse,
    JSONRPCSuccessResponse,
    MessageSendParams,
    MethodNotFoundError,
    Part,
    Role,
    SendMessageRequest,
    SendStreamingMessageRequest,
    Task,
    TaskIdParams,
    TaskNotCancelableError,
    TaskNotFoundError,
    TaskQueryParams,
    TaskStatus,
    TextPart,
    UnsupportedOperationError,
)
from a2a.types import Message as A2AMessage
from a2a.types import TaskState as A2ATaskState
from agent_hub_common import (
    MAX_MESSAGE_PART_BYTES,
    MAX_TYPED_RESULT_BYTES,
    SCHEMA_VERSION,
    UNKNOWN,
    WORKER_STANDING_ROLES,
    AgentProfile,
    CloseoutResult,
    HubSettings,
    ImplementerResult,
    MetaKeys,
    ModelSource,
    RebaseResult,
    ReviewerResult,
    StandingRole,
    TaskResult,
    TaskRole,
    TaskState,
    validate_agent_name,
)
from agent_hub_common.compatibility import installed_version, result_schema_fingerprint
from agent_hub_common.waits import (
    EffectiveWaitProfile,
    WaitAdvertisement,
    negotiate_wait,
    valid_wait_mode,
)
from fastapi import Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from .accounting import note_a2a
from .bridge_source import bridge_revision_warning, sanitize_bridge_source
from .closeout import SafeCloseoutError
from .store import (
    SUPERSEDED_WORKER_RECOVERY,
    AgentRecord,
    Claimant,
    ConflictError,
    DuplicateAgentError,
    GrantSessionRecord,
    HubStore,
    IdempotencyConflictError,
    MessageRecord,
    NotFoundError,
    PayloadTooLargeError,
    Released,
    TaskRecord,
    _json_size_bytes,
    _normalize_part,
    _robomate_revision,
)


def _join_layers(
    settings: HubSettings, worktree_manager: Any | None, agent_name: str
) -> tuple[str | None, str | None, str | None]:
    """Load `setup` and the agent's model/effort pins for a join (M2 Step 7b, #314).

    Returns (setup, pin_model, pin_effort) from the configuration layers
    (Step 5). An invalid layer file refuses the join naming the file and key.
    Shared with the orchestrator join via `join_config` (r1-4).
    """

    from agent_hub_common.config_layers import ConfigLayerError

    from .join_config import join_config_from_manager

    try:
        return join_config_from_manager(worktree_manager, settings.state_dir, agent_name)
    except ConfigLayerError as exc:
        raise _invalid(str(exc)) from exc
    except Exception as exc:
        raise _invalid(str(exc)) from exc


logger = logging.getLogger(__name__)

JOIN_TEXT = "READY"
NEXT_TEXT = "NEXT"
_INVALID_CLOSEOUT_REQUEST = (
    "invalid closeout report request; call submit_closeout_report with the requested run_id "
    "and a report object without credentials"
)
SSE_MEDIA_TYPE = "text/event-stream"
# Proxies that buffer would defeat the point of holding the response open.
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

# The typed body each role's result is validated against (§4.4). A task whose
# role has no entry is validated by the shape of what the worker sent.
RESULT_MODELS: dict[TaskRole, type[TaskResult]] = {
    TaskRole.IMPLEMENTER: ImplementerResult,
    TaskRole.REVIEWER: ReviewerResult,
    TaskRole.REBASE: RebaseResult,
    TaskRole.CLOSEOUT: CloseoutResult,
}

SUPPORTED_METHODS = frozenset({"message/send", "message/stream", "tasks/get", "tasks/cancel"})

RequestId = str | int | None
A2AErrorModel = (
    JSONRPCError
    | JSONParseError
    | InvalidParamsError
    | InvalidRequestError
    | MethodNotFoundError
    | TaskNotFoundError
    | TaskNotCancelableError
    | UnsupportedOperationError
    | InternalError
)


class ProtocolError(Exception):
    """A refusal that must be reported as a JSON-RPC error, not an exception."""

    def __init__(self, error: A2AErrorModel) -> None:
        super().__init__(error.message)
        self.error = error


class SafeCloseoutProtocolError(ProtocolError):
    """Closeout detail already sanitized by the report validator."""


class MissingRequiredFieldError(ProtocolError):
    """Raised when a required mutation field is missing."""

    def __init__(self, message: str) -> None:
        super().__init__(InvalidParamsError(message=message))


class ResultValidationError(ProtocolError):
    """Raised when a typed task result fails validation."""

    def __init__(self, message: str) -> None:
        super().__init__(InvalidParamsError(message=message))


class UnsupportedSchemaVersionError(ProtocolError):
    """Raised when an unsupported hub.schema_version is encountered."""

    def __init__(self, version: Any = None, *, missing: bool = False) -> None:
        # Only small integer versions are useful diagnostics. Never echo arbitrary metadata.
        shown = f" (got {version})" if type(version) is int and abs(version) < 1000 else ""
        reason = (
            f"metadata.{MetaKeys.SCHEMA_VERSION} is required"
            if missing
            else f"unsupported schema_version{shown}"
        )
        super().__init__(
            InvalidParamsError(
                message=f"{reason}; metadata.{MetaKeys.SCHEMA_VERSION} "
                f"must be integer {SCHEMA_VERSION}. Ask the operator to check the bridge and "
                "hub versions"
            )
        )


def _invalid(message: str) -> ProtocolError:
    return ProtocolError(InvalidParamsError(message=message))


def _check_schema_version(metadata: Mapping[str, Any]) -> None:
    if MetaKeys.SCHEMA_VERSION in metadata:
        version = metadata[MetaKeys.SCHEMA_VERSION]
        if type(version) is not int or version != SCHEMA_VERSION:
            raise UnsupportedSchemaVersionError(version)


def _require_schema_version(metadata: Mapping[str, Any]) -> None:
    if MetaKeys.SCHEMA_VERSION not in metadata:
        raise UnsupportedSchemaVersionError(missing=True)
    version = metadata[MetaKeys.SCHEMA_VERSION]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(version)


def _require_operation_id(metadata: Mapping[str, Any]) -> str:
    if MetaKeys.OPERATION_ID not in metadata:
        raise MissingRequiredFieldError(f"metadata.{MetaKeys.OPERATION_ID} is required")
    operation_id = metadata[MetaKeys.OPERATION_ID]
    if not isinstance(operation_id, str) or not operation_id.strip():
        raise MissingRequiredFieldError(
            f"metadata.{MetaKeys.OPERATION_ID} must be a non-empty string"
        )
    return operation_id.strip()


def _require_worker_instance_id(metadata: Mapping[str, Any]) -> str:
    value = metadata.get(MetaKeys.WORKER_INSTANCE_ID)
    if not isinstance(value, str) or not value.strip():
        raise MissingRequiredFieldError(
            f"metadata.{MetaKeys.WORKER_INSTANCE_ID} must be a non-empty string"
        )
    return value.strip()


def _require_result(metadata: Mapping[str, Any]) -> dict[str, Any]:
    if MetaKeys.RESULT not in metadata or metadata[MetaKeys.RESULT] is None:
        raise ResultValidationError(
            f"metadata.{MetaKeys.RESULT} is required; use submit_result with the object from "
            "your assigned role guide"
        )
    raw_result = metadata[MetaKeys.RESULT]
    if not isinstance(raw_result, dict):
        raise ResultValidationError(
            f"metadata.{MetaKeys.RESULT} must be an object; use submit_result with the schema "
            "from your assigned role guide"
        )
    return dict(raw_result)


def _hash_payload(payload: dict[str, Any]) -> str:
    serialized = json.dumps(payload, sort_keys=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _error_response(
    request_id: RequestId,
    error: A2AErrorModel,
    status_code: int = 200,
) -> JSONResponse:
    body = JSONRPCErrorResponse(id=request_id, error=error)
    return JSONResponse(body.model_dump(mode="json", exclude_none=True), status_code=status_code)


def parse_error_response() -> JSONResponse:
    """Report a body that is not JSON at all, per JSON-RPC."""

    return _error_response(None, JSONParseError())


def _success_body(request_id: RequestId, result: Task | A2AMessage) -> dict[str, Any]:
    body = JSONRPCSuccessResponse(id=request_id, result=result)
    return body.model_dump(mode="json", exclude_none=True)


def _sse(chunk: Mapping[str, Any]) -> bytes:
    return f"data: {json.dumps(chunk)}\n\n".encode()


def _text(message: A2AMessage) -> str:
    """Join the message's text parts; non-text parts carry no worker intent."""

    return "".join(
        part.root.text for part in message.parts if isinstance(part.root, TextPart)
    ).strip()


def _metadata(message: A2AMessage) -> dict[str, Any]:
    return dict(message.metadata or {})


def _check_message_part_sizes(message: A2AMessage) -> None:
    """Reject every oversized A2A part, including intents not persisted."""

    for index, part in enumerate(message.parts, start=1):
        value = part.root.model_dump(mode="json", by_alias=True, exclude_none=True)
        part_size = _json_size_bytes(value)
        if part_size > MAX_MESSAGE_PART_BYTES:
            raise PayloadTooLargeError(
                f"message part {index} is {part_size} bytes; maximum is "
                f"{MAX_MESSAGE_PART_BYTES} bytes. Store work product in GitHub and "
                "send a URL or compact reference instead."
            )


def _string_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise _invalid(f"metadata.{field} must be a list of strings")
    return [str(item) for item in value]


def _profile_text(metadata: Mapping[str, Any], key: MetaKeys) -> str | None:
    """Read one self-reported profile string; absent, blank or `unknown` is None."""

    value = metadata.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid(f"metadata.{key} must be a string")
    text = value.strip()
    return None if text in ("", UNKNOWN) else text


def _source_value(metadata: Mapping[str, Any], key: MetaKeys) -> ModelSource:
    raw = _profile_text(metadata, key) or UNKNOWN
    try:
        return ModelSource(raw)
    except ValueError as exc:
        allowed = ", ".join(item.value for item in ModelSource)
        raise _invalid(f"metadata.{key} must be one of {allowed}") from exc


def _profile(metadata: Mapping[str, Any]) -> AgentProfile:
    """Read the identity profile a check-in carries (§4.3).

    Whatever the worker does not report is recorded as `unknown`. A model with
    no stated source is refused rather than assigned one, and a source with no
    model is dropped, so `model_source` always describes the recorded model.
    `hub.declared_model` is recorded beside it as reported and never feeds
    `model` (#77): a check-in from a worker that predates it reads `unknown`.
    """

    model = _profile_text(metadata, MetaKeys.MODEL)
    source = _source_value(metadata, MetaKeys.MODEL_SOURCE)
    if model is None:
        source = ModelSource.UNKNOWN
    elif source is ModelSource.UNKNOWN:
        raise _invalid(
            f"metadata.{MetaKeys.MODEL} needs metadata.{MetaKeys.MODEL_SOURCE} "
            f"({ModelSource.ENV.value} or {ModelSource.DECLARED.value})"
        )
    harness = _profile_text(metadata, MetaKeys.HARNESS) or UNKNOWN
    harness_source = _source_value(metadata, MetaKeys.HARNESS_SOURCE)
    if harness == UNKNOWN:
        harness_source = ModelSource.UNKNOWN
    effort = _profile_text(metadata, MetaKeys.EFFORT) or UNKNOWN
    effort_source = _source_value(metadata, MetaKeys.EFFORT_SOURCE)
    if effort == UNKNOWN:
        effort_source = ModelSource.UNKNOWN
    capabilities = _string_list(metadata.get(MetaKeys.CAPABILITIES), MetaKeys.CAPABILITIES)
    return AgentProfile(
        harness=harness,
        harness_version=_profile_text(metadata, MetaKeys.HARNESS_VERSION) or UNKNOWN,
        provider=_profile_text(metadata, MetaKeys.PROVIDER) or UNKNOWN,
        model=model or UNKNOWN,
        model_source=source,
        capabilities=tuple(dict.fromkeys(item.strip() for item in capabilities if item.strip())),
        workspace_id=_profile_text(metadata, MetaKeys.WORKSPACE_ID),
        declared_model=_profile_text(metadata, MetaKeys.DECLARED_MODEL) or UNKNOWN,
        harness_source=harness_source,
        effort=effort,
        effort_source=effort_source,
    )


def _agent_message(
    text: str,
    *,
    context_id: str | None = None,
    task_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> A2AMessage:
    """Build a message from the hub back to a worker."""

    return A2AMessage(
        message_id=uuid4().hex,
        role=Role.agent,
        parts=[Part(root=TextPart(text=text))],
        context_id=context_id,
        task_id=task_id,
        metadata=dict(metadata) if metadata else None,
    )


def _stored_message(record: MessageRecord) -> A2AMessage:
    return A2AMessage(
        message_id=str(record.id),
        role=Role.user if record.direction == "to_alice" else Role.agent,
        parts=[Part.model_validate(_normalize_part(part)) for part in record.parts],
        context_id=record.context_id,
        task_id=record.task_id,
        metadata={MetaKeys.SENDER: record.sender, MetaKeys.TS: record.ts},
    )


def _artifacts(record: TaskRecord) -> list[Artifact] | None:
    """Expose a worker's reported artifacts — PR URL, SHAs — on the task."""

    result = record.result or {}
    artifacts = []
    reported = result.get("artifacts")
    if isinstance(reported, list):
        for item in reported:
            payload = item if isinstance(item, dict) else {"value": item}
            name = payload.get("name")
            artifacts.append(
                Artifact(
                    artifact_id=uuid4().hex,
                    name=str(name) if isinstance(name, str) else None,
                    parts=[Part(root=TextPart(text=json.dumps(payload, sort_keys=True)))],
                )
            )
    for field in ("pr_url", "head_sha", "reviewed_head_sha", "review_url"):
        val = result.get(field)
        if isinstance(val, str) and val:
            artifacts.append(
                Artifact(
                    artifact_id=uuid4().hex,
                    name=field,
                    parts=[Part(root=TextPart(text=val))],
                )
            )
    return artifacts or None


def _task_object(
    record: TaskRecord,
    context_id: str,
    history: list[A2AMessage] | None = None,
    status_message: A2AMessage | None = None,
) -> Task:
    """Render a stored task as the A2A Task a worker or debugger receives."""

    bound_head: dict[str, Any] = (
        {} if record.pr_head_sha is None else {MetaKeys.PR_HEAD_SHA: record.pr_head_sha}
    )
    # Run identity travels with the assignment so an agent can cite it (M2 Step 3).
    run_identity: dict[str, Any] = {}
    if record.run_id is not None:
        run_identity[MetaKeys.RUN_ID] = record.run_id
    if record.statement_sha256 is not None:
        run_identity[MetaKeys.STATEMENT_SHA256] = record.statement_sha256
    # Named branch travels with the assignment so the implementer knows which
    # `robomate/<hub>/<agent>/<label>` branch to create (M2 Step 7c, #315).
    # Additive, so wire `hub.schema_version` stays 1 (mvp-spec §3).
    if record.branch is not None:
        run_identity[MetaKeys.BRANCH] = record.branch
    if record.start_from is not None:
        run_identity[MetaKeys.START_FROM] = record.start_from
    if record.closeout_context is not None:
        run_identity[MetaKeys.CLOSEOUT_CONTEXT] = record.closeout_context
    # Redelivery marker (#326): additive metadata, so wire `hub.schema_version`
    # stays 1 (mvp-spec §3). Only present when true, so older clients ignore it.
    redelivery: dict[str, Any] = (
        {MetaKeys.ALREADY_HELD: True} if getattr(record, "already_held", False) else {}
    )
    if status_message is None:
        status_message = _agent_message(
            record.instructions,
            context_id=context_id,
            task_id=record.id,
            metadata={
                MetaKeys.KIND: "assignment",
                MetaKeys.ROLE: record.role,
                MetaKeys.TITLE: record.title,
            }
            | bound_head
            | run_identity
            | redelivery,
        )
    return Task(
        id=record.id,
        context_id=context_id,
        status=TaskStatus(
            state=A2ATaskState(record.state.value),
            timestamp=record.updated,
            message=status_message,
        ),
        history=history,
        artifacts=_artifacts(record),
        metadata={
            MetaKeys.ROLE: record.role,
            MetaKeys.TITLE: record.title,
            MetaKeys.ASSIGNEE: record.assignee,
            MetaKeys.LEASE_EXPIRES: record.lease_expires,
            MetaKeys.RESULT: record.result,
        }
        | bound_head
        | run_identity
        | redelivery,
    )


@dataclass(frozen=True, slots=True)
class A2AProtocol:
    """Maps A2A calls onto hub state and tracks negotiated instance hold limits."""

    store: HubStore
    settings: HubSettings
    # Worktree creation at join (M2 Step 7a, #244). None for hubs without a
    # repository context (test hubs, the `hub` entry point): no worktree is
    # created and the bridge's path is echoed.
    worktree_manager: Any | None = None
    _wait_profiles: dict[str, tuple[str, EffectiveWaitProfile, str | None]] = dataclass_field(
        default_factory=dict, init=False
    )

    def _wait_advertisement(self, metadata: Mapping[str, Any]) -> WaitAdvertisement | None:
        if MetaKeys.WAIT_ADVERTISEMENT not in metadata:
            return None
        try:
            return WaitAdvertisement.from_wire(metadata[MetaKeys.WAIT_ADVERTISEMENT])
        except ValueError as exc:
            raise _invalid(f"metadata.{MetaKeys.WAIT_ADVERTISEMENT}: {exc}") from exc

    def _harness_mode(self, metadata: Mapping[str, Any]) -> str | None:
        """The launch mode a bridge declared, if it sent one (#775)."""

        if MetaKeys.HARNESS_MODE not in metadata:
            return None
        value = metadata[MetaKeys.HARNESS_MODE]
        if not valid_wait_mode(value):
            raise _invalid(f"metadata.{MetaKeys.HARNESS_MODE} must be a lowercase identifier")
        return str(value)

    def _wait_profile(
        self,
        agent: AgentRecord,
        ad: WaitAdvertisement | None,
        *,
        launch_mode: str | None = None,
        new_join: bool = False,
    ) -> EffectiveWaitProfile:
        current = self._wait_profiles.get(agent.name)
        if not new_join and current is not None and current[0] == agent.worker_instance_id:
            if launch_mode is not None and current[2] != launch_mode:
                self._wait_profiles[agent.name] = (current[0], current[1], launch_mode)
            return current[1]
        profile = negotiate_wait(agent.harness, agent.harness_source, ad, self.settings.max_wait_s)
        # An old-client call immediately after restart uses the fallback without
        # binding it. A subsequent resume advertisement can still restore the cap.
        if new_join or ad is not None:
            self._wait_profiles[agent.name] = (agent.worker_instance_id, profile, launch_mode)
        return profile

    def worker_wait_profiles(self) -> dict[str, dict[str, Any]]:
        """The negotiated worker profiles, for ``robomate status`` (#775).

        In-memory only, like the negotiation it reports: a hub restart clears
        it and the next re-advertisement restores it. A profile without a
        launched mode names ``launch_mode`` as ``unknown`` rather than omitting
        it, so a rejoin after a restart without one is reported as unknown and
        status can say its fallback could not be judged (#852). Additive, so
        wire ``hub.schema_version`` stays 1.
        """

        return {
            name: asdict(profile) | {"launch_mode": launch_mode or UNKNOWN}
            for name, (_instance, profile, launch_mode) in self._wait_profiles.items()
        }

    async def dispatch(
        self,
        payload: Any,
        remote_addr: str | None = None,
        *,
        grant_session: GrantSessionRecord | None = None,
    ) -> Response:
        """Route one JSON-RPC request, turning refusals into error responses.

        remote_addr: the transport peer the request arrived from, recorded on
        check-in and heartbeat as an observation (#126). The caller takes it
        from the connection, never from anything the worker sent.
        """

        if not isinstance(payload, dict):
            return _error_response(None, InvalidRequestError())
        request_id = payload.get("id")
        request_id = request_id if isinstance(request_id, str | int) else None
        method = payload.get("method")
        if not isinstance(method, str):
            return _error_response(request_id, InvalidRequestError())
        if method not in SUPPORTED_METHODS:
            return _error_response(request_id, MethodNotFoundError())

        params = payload.get("params")
        raw_message = params.get("message") if isinstance(params, dict) else None
        raw_meta = raw_message.get("metadata") if isinstance(raw_message, dict) else None
        closeout_intent = (
            isinstance(raw_meta, dict) and raw_meta.get(MetaKeys.KIND) == "closeout_report"
        )
        error: A2AErrorModel
        try:
            return await self._dispatch(
                method, payload, request_id, remote_addr, grant_session=grant_session
            )
        except (
            ResultValidationError,
            UnsupportedSchemaVersionError,
            MissingRequiredFieldError,
            PayloadTooLargeError,
        ) as exc:
            if closeout_intent and isinstance(exc, ProtocolError):
                error = InvalidParamsError(message=_INVALID_CLOSEOUT_REQUEST)
            elif isinstance(exc, ProtocolError):
                error = exc.error
            else:
                error = InvalidParamsError(message=str(exc))
            return _error_response(request_id, error, status_code=400)
        except (DuplicateAgentError, IdempotencyConflictError) as exc:
            return _error_response(
                request_id, InvalidRequestError(message=str(exc)), status_code=409
            )
        except ProtocolError as exc:
            error = (
                InvalidParamsError(message=_INVALID_CLOSEOUT_REQUEST)
                if closeout_intent and not isinstance(exc, SafeCloseoutProtocolError)
                else exc.error
            )
            return _error_response(request_id, error)
        except NotFoundError as exc:
            return _error_response(request_id, InvalidParamsError(message=str(exc)))
        except ConflictError as exc:
            return _error_response(request_id, InvalidRequestError(message=str(exc)))
        except Exception:
            logger.exception("Unhandled error serving %s", method)
            return _error_response(
                request_id,
                InternalError(message="internal hub error; report the failed call to the operator"),
            )

    async def _dispatch(
        self,
        method: str,
        payload: Any,
        request_id: RequestId,
        remote_addr: str | None,
        *,
        grant_session: GrantSessionRecord | None = None,
    ) -> Response:
        if method == "message/send":
            params = _validate(SendMessageRequest, payload).params
            _check_message_part_sizes(params.message)
            return JSONResponse(
                _success_body(
                    request_id, self._send(params, remote_addr, grant_session=grant_session)
                )
            )
        if method == "message/stream":
            params = _validate(SendStreamingMessageRequest, payload).params
            _check_message_part_sizes(params.message)
            return self._stream(request_id, params, grant_session=grant_session)
        if method == "tasks/get":
            query = _validate(GetTaskRequest, payload).params
            return JSONResponse(_success_body(request_id, self._get_task(query)))
        cancel = _validate(CancelTaskRequest, payload).params
        return JSONResponse(_success_body(request_id, self._cancel_task(cancel)))

    # -- message/send -------------------------------------------------------

    def _send(
        self,
        params: MessageSendParams,
        remote_addr: str | None,
        *,
        grant_session: GrantSessionRecord | None = None,
    ) -> Task | A2AMessage:
        message = params.message
        metadata = _metadata(message)
        if message.task_id is None:
            if metadata.get(MetaKeys.KIND) == "closeout_report":
                _require_schema_version(metadata)
                agent = self._resolve_agent(message, metadata, grant_session=grant_session)
                self.store.note_worker_call(
                    agent.name, agent.worker_instance_id, "submit_closeout_report"
                )
                try:
                    body = json.loads(_text(message))
                    if (
                        not isinstance(body, dict)
                        or set(body) != {"run_id", "report"}
                        or not isinstance(body["run_id"], str)
                    ):
                        raise ValueError("invalid closeout submission envelope")
                    receipt = self.store.submit_closeout_report(
                        body["run_id"],
                        agent.name,
                        agent.worker_instance_id,
                        "worker",
                        body["report"],
                    )
                except SafeCloseoutError as exc:
                    raise SafeCloseoutProtocolError(InvalidParamsError(message=str(exc))) from None
                except (ValueError, TypeError):
                    raise _invalid(
                        "invalid closeout report; check schema, run and"
                        " known-credential restrictions"
                    ) from None
                return _agent_message(
                    json.dumps(receipt),
                    context_id=agent.context_id,
                    metadata={MetaKeys.KIND: "closeout_report_ack"},
                )
            if metadata.get(MetaKeys.KIND) == "heartbeat":
                return self._heartbeat(message, metadata, remote_addr, grant_session=grant_session)
            return self._join_worker(message, metadata, remote_addr, grant_session=grant_session)

        agent = self._resolve_agent(message, metadata, grant_session=grant_session)
        task = self._owned_task(message.task_id, agent)
        kind = metadata.get(MetaKeys.KIND, "progress")
        self.store.note_worker_call(agent.name, agent.worker_instance_id, str(kind)[:32])
        if kind == "result":
            return self._result(task, agent, _text(message), metadata)
        if kind == "progress":
            _require_schema_version(metadata)
            operation_id = _require_operation_id(metadata)
            note = _text(message)
            payload_hash = _hash_payload(
                {
                    "intent": "progress",
                    "task_id": task.id,
                    "note": note,
                }
            )
            resp_ack = _agent_message(
                "noted",
                context_id=agent.context_id,
                task_id=task.id,
                metadata={MetaKeys.KIND: "progress_ack"},
            )
            resp_json, _ = self.store.record_progress(
                task.id,
                agent.name,
                note,
                operation_id=operation_id,
                payload_hash=payload_hash,
                response_builder=lambda: json.dumps(
                    resp_ack.model_dump(mode="json", exclude_none=True)
                ),
            )
            return A2AMessage.model_validate(json.loads(resp_json))
        raise _invalid(f"metadata.{MetaKeys.KIND} {kind!r} is not a message/send intent on a task")

    def _bridge_compatibility(
        self,
        agent_name: str,
        metadata: Mapping[str, Any],
        bridge_source: Mapping[str, Any] | None = None,
    ) -> dict[str, str | None]:
        bridge_version = _profile_text(metadata, MetaKeys.BRIDGE_VERSION)
        if bridge_version is not None and not re.fullmatch(
            r"[a-zA-Z0-9.+!_-]{1,128}", bridge_version
        ):
            raise _invalid(f"metadata.{MetaKeys.BRIDGE_VERSION} must be a package version")
        fingerprint = metadata.get(MetaKeys.RESULT_SCHEMA_SHA256)
        if fingerprint is not None and (
            not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
        ):
            raise _invalid(f"metadata.{MetaKeys.RESULT_SCHEMA_SHA256} must be a SHA-256 digest")

        hub_version = installed_version("agent-hub")
        hub_fingerprint = result_schema_fingerprint(*RESULT_MODELS.values())
        warnings = []
        if bridge_version is not None and hub_version != UNKNOWN and bridge_version != hub_version:
            warnings.append(f"bridge version mismatch (bridge {bridge_version}, hub {hub_version})")
        # #814: two commits with the same package version pass the comparison
        # above silently. Name a reported commit that differs from the code
        # this hub runs, so the mismatch is visible at join and in the manifest.
        if warning := bridge_revision_warning(bridge_source, _robomate_revision()):
            warnings.append(warning)
        if fingerprint is None:
            warnings.append("bridge did not report a result schema fingerprint")
        elif fingerprint != hub_fingerprint:
            warnings.append("result schema fingerprint mismatch")
            warning = ". ".join(warnings)
            logger.warning("Worker %s registration refused: %s", agent_name, warning)
            raise _invalid(
                f"worker {agent_name} registration refused: {warning}. "
                "Ask the operator to update the bridge install and restart the agents."
            )
        if warnings:
            warnings.append("Ask the operator to verify the bridge install matches the hub")
        return {
            "bridge_version": bridge_version,
            "hub_version": hub_version,
            "result_schema_sha256": fingerprint,
            "hub_result_schema_sha256": hub_fingerprint,
            "status": "unverified" if fingerprint is None else "compatible",
            "warning": ". ".join(warnings) or None,
        }

    def _join_worker(
        self,
        message: A2AMessage,
        metadata: dict[str, Any],
        remote_addr: str | None,
        *,
        grant_session: GrantSessionRecord | None = None,
    ) -> A2AMessage:
        if _text(message).upper() != JOIN_TEXT:
            raise _invalid(f"a message with no taskId must be the {JOIN_TEXT} join")
        _require_schema_version(metadata)
        operation_id = _require_operation_id(metadata)
        worker_instance_id = _require_worker_instance_id(metadata)
        name = metadata.get(MetaKeys.AGENT)
        if not isinstance(name, str) or not name.strip():
            raise _invalid(f"join requires metadata.{MetaKeys.AGENT}")
        try:
            agent_name = validate_agent_name(name.strip())
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        raw_role = _profile_text(metadata, MetaKeys.STANDING_ROLE)
        try:
            standing_role = StandingRole(raw_role or "")
        except ValueError as exc:
            allowed = ", ".join(r.value for r in WORKER_STANDING_ROLES)
            raise _invalid(f"metadata.{MetaKeys.STANDING_ROLE} must be one of {allowed}") from exc
        if standing_role not in WORKER_STANDING_ROLES:
            allowed = ", ".join(r.value for r in WORKER_STANDING_ROLES)
            raise _invalid(f"metadata.{MetaKeys.STANDING_ROLE} must be one of {allowed}")
        if grant_session is not None and (
            agent_name != grant_session.agent_name or standing_role != grant_session.standing_role
        ):
            raise _invalid(
                "this grant session is scoped to a different agent name or standing role; "
                "use the name and role the operator minted the grant for"
            )
        raw_takeover = metadata.get(MetaKeys.TAKEOVER, False)
        if not isinstance(raw_takeover, bool):
            raise _invalid(f"metadata.{MetaKeys.TAKEOVER} must be a boolean")
        takeover = raw_takeover
        try:
            bridge_source = sanitize_bridge_source(metadata.get(MetaKeys.BRIDGE_SOURCE))
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        compatibility = self._bridge_compatibility(agent_name, metadata, bridge_source)
        profile = _profile(metadata)
        ad = self._wait_advertisement(metadata)
        launch_mode = self._harness_mode(metadata)
        join_setup, pin_model, pin_effort = _join_layers(
            self.settings, self.worktree_manager, agent_name
        )
        if pin_effort is not None:
            profile = replace(profile, effort=pin_effort, effort_source=ModelSource.ENV)
        # Explicit `HUB_WORKSPACE` vs the bridge-cwd fallback (r2-2 on #244):
        # an explicit workspace with no matching identity is refused; the
        # fallback stays lenient and gets a generated worktree.
        raw_explicit = metadata.get(MetaKeys.WORKSPACE_EXPLICIT, False)
        if not isinstance(raw_explicit, bool):
            raise _invalid(f"metadata.{MetaKeys.WORKSPACE_EXPLICIT} must be a boolean")
        workspace_explicit = raw_explicit
        raw_path = metadata.get(MetaKeys.WORKSPACE_PATH)
        if raw_path is not None and (not isinstance(raw_path, str) or not raw_path.strip()):
            raise _invalid(f"metadata.{MetaKeys.WORKSPACE_PATH} must be a non-empty string")
        reported_path = raw_path.strip() if isinstance(raw_path, str) else None

        # Capture the bridge's own identity before substituting the hub's worktree (#510).
        claimant = Claimant(
            bridge_path=reported_path,
            bridge_workspace_id=profile.workspace_id,
            explicit=workspace_explicit,
        )

        workspace_path: str | None = None
        workspace_kind: str | None = None
        adopted_info: dict[str, Any] | None = None
        join_route = "grant" if grant_session is not None else "bearer"
        grant_start_from = grant_session.start_from if grant_session is not None else None
        skip_claimant_check = bool(grant_session is not None and grant_session.allow_takeover)

        if grant_session is not None and grant_session.adopt_workspace:
            from .worktrees import WorktreeError, validate_adopted_workspace

            try:
                adopted_path, adopted_id = validate_adopted_workspace(
                    reported_path,
                    agent_name=agent_name,
                    store=self.store,
                    settings=self.settings,
                    worktree_manager=self.worktree_manager,
                )
            except WorktreeError as exc:
                raise _invalid(str(exc)) from exc
            profile = replace(profile, workspace_id=adopted_id)
            workspace_path = adopted_path
            workspace_kind = "adopted"
            adopted_info = {}
            adopted_branch = _profile_text(metadata, MetaKeys.ADOPTED_BRANCH)
            if adopted_branch is not None:
                adopted_info["branch"] = adopted_branch
            adopted_head = _profile_text(metadata, MetaKeys.ADOPTED_HEAD_SHA)
            if adopted_head is not None:
                adopted_info["head_sha"] = adopted_head
            if isinstance(metadata.get(MetaKeys.ADOPTED_DIRTY), bool):
                adopted_info["dirty"] = metadata[MetaKeys.ADOPTED_DIRTY]
            if not adopted_info:
                adopted_info = None
        elif workspace_explicit:
            if profile.workspace_id is None:
                raise _invalid(
                    f"explicit HUB_WORKSPACE {reported_path or '(unset)'} has no matching "
                    f"identity for agent {agent_name!r}; provision a clone with "
                    "robomate workspace --clone "
                    "for that agent, or unset HUB_WORKSPACE to use a generated worktree"
                )
            if reported_path is None:
                raise _invalid(
                    f"explicit join for agent {agent_name!r} names no "
                    f"metadata.{MetaKeys.WORKSPACE_PATH}"
                )
            workspace_path = reported_path
            workspace_kind = "clone"
        elif self.worktree_manager is not None:
            from .worktrees import WorktreeError

            try:
                worktree_path, worktree_id = self.worktree_manager.ensure(agent_name)
            except Exception as exc:
                if isinstance(exc, WorktreeError):
                    raise _invalid(str(exc)) from exc
                raise
            profile = replace(profile, workspace_id=worktree_id)
            workspace_path = str(worktree_path)
            workspace_kind = "worktree"

        payload_hash = _hash_payload(
            {
                "intent": "join",
                "agent": agent_name,
                "standing_role": standing_role.value,
                "takeover": takeover,
                "worker_instance_id": worker_instance_id,
                "capabilities": sorted(profile.capabilities),
                "harness": profile.harness,
                "harness_source": profile.harness_source.value,
                "harness_version": profile.harness_version,
                "provider": profile.provider,
                "model": profile.model,
                **({"pin_model": pin_model} if pin_model is not None else {}),
                "model_source": profile.model_source.value,
                "declared_model": profile.declared_model,
                "effort": profile.effort,
                "effort_source": profile.effort_source.value,
                "workspace_id": profile.workspace_id,
                "workspace_path": workspace_path,
                "workspace_kind": workspace_kind,
                "workspace_explicit": workspace_explicit,
                "join_route": join_route,
                **({"start_from": grant_start_from} if grant_start_from is not None else {}),
                "setup": join_setup,
            }
            | ({"wait_advertisement": asdict(ad)} if ad is not None else {})
            | ({"harness_mode": launch_mode} if launch_mode is not None else {})
            | ({"bridge_source": bridge_source} if bridge_source is not None else {})
            | {
                key: metadata[key]
                for key in (MetaKeys.BRIDGE_VERSION, MetaKeys.RESULT_SCHEMA_SHA256)
                if key in metadata
            }
        )

        def _build_ack(agent: AgentRecord) -> str:
            ack_meta: dict[str, Any] = {
                MetaKeys.KIND: "join_ack",
                MetaKeys.AGENT: agent.name,
                MetaKeys.STATUS: agent.status.value,
                MetaKeys.WORKER_INSTANCE_ID: agent.worker_instance_id,
                MetaKeys.STANDING_ROLE: agent.standing_role.value,
                MetaKeys.BRIDGE_COMPATIBILITY: compatibility,
                MetaKeys.JOIN_ROUTE: agent.join_route or join_route,
            }
            if agent.workspace_id is not None:
                ack_meta[MetaKeys.WORKSPACE_ID] = agent.workspace_id
            if agent.workspace_path is not None:
                ack_meta[MetaKeys.WORKSPACE_PATH] = agent.workspace_path
            if agent.workspace_kind is not None:
                ack_meta[MetaKeys.WORKSPACE_KIND] = agent.workspace_kind
            if agent.start_from is not None:
                ack_meta[MetaKeys.START_FROM] = agent.start_from
            if agent.reattached_task is not None:
                ack_meta[MetaKeys.REATTACHED_TASK] = agent.reattached_task
            ack_meta[MetaKeys.MODEL] = agent.model
            ack_meta[MetaKeys.MODEL_SOURCE] = agent.model_source.value
            ack_meta[MetaKeys.EFFORT] = agent.effort
            ack_meta[MetaKeys.EFFORT_SOURCE] = agent.effort_source.value
            if join_setup is not None:
                ack_meta[MetaKeys.SETUP] = join_setup
            return json.dumps(
                _agent_message(
                    "REGISTERED",
                    context_id=agent.context_id,
                    metadata=ack_meta,
                ).model_dump(mode="json", exclude_none=True)
            )

        resp_json, registered = self.store.register_worker(
            agent_name,
            profile,
            standing_role=standing_role,
            takeover=takeover,
            worker_instance_id=worker_instance_id,
            operation_id=operation_id,
            payload_hash=payload_hash,
            response_builder=_build_ack,
            remote_addr=remote_addr,
            workspace_path=workspace_path,
            workspace_kind=workspace_kind,
            claimant=claimant,
            pin_model=pin_model,
            bridge_compatibility=compatibility,
            bridge_source=bridge_source,
            join_route=join_route,
            start_from=grant_start_from,
            skip_claimant_check=skip_claimant_check,
            adopted_info=adopted_info,
        )
        if registered and compatibility["warning"]:
            logger.warning("Worker %s registration: %s", agent_name, compatibility["warning"])
        note_a2a(actor=agent_name)
        response = A2AMessage.model_validate(json.loads(resp_json))
        # A replayed check-in names the instance it registered; a refused one
        # never gets here.
        instance = (response.metadata or {}).get(MetaKeys.WORKER_INSTANCE_ID)
        if isinstance(instance, str) and instance:
            self.store.note_worker_call(agent_name, instance, "join")
            agent = self.store.agent_by_name(agent_name)
            if agent is not None and agent.worker_instance_id == instance:
                response.metadata = (response.metadata or {}) | {
                    MetaKeys.WAIT_PROFILE: asdict(
                        self._wait_profile(agent, ad, launch_mode=launch_mode, new_join=registered)
                    )
                }
        return response

    def _heartbeat(
        self,
        message: A2AMessage,
        metadata: dict[str, Any],
        remote_addr: str | None,
        *,
        grant_session: GrantSessionRecord | None = None,
    ) -> A2AMessage:
        _require_schema_version(metadata)
        name = metadata.get(MetaKeys.AGENT)
        if not isinstance(name, str) or not name.strip():
            raise _invalid(f"heartbeat requires metadata.{MetaKeys.AGENT}")
        instance_id = _require_worker_instance_id(metadata)
        current_task_id = metadata.get(MetaKeys.CURRENT_TASK_ID)
        if current_task_id is not None and (
            not isinstance(current_task_id, str) or not current_task_id.strip()
        ):
            raise _invalid(
                f"metadata.{MetaKeys.CURRENT_TASK_ID} must be a non-empty string when present"
            )
        agent_name = name.strip()
        if grant_session is not None and agent_name != grant_session.agent_name:
            raise _invalid("this grant session is scoped to a different agent")
        ad = self._wait_advertisement(metadata)
        launch_mode = self._harness_mode(metadata)
        if metadata.get(MetaKeys.DETACH) is True:
            # The instance's last word as it shuts down (#115).
            accepted = self.store.detach(agent_name, instance_id)
        else:
            accepted = self.store.heartbeat(
                agent_name,
                instance_id,
                None if current_task_id is None else current_task_id.strip(),
                remote_addr=remote_addr,
            )
        agent = self.store.agent_by_name(agent_name)
        if agent is not None:
            note_a2a(actor=agent.name)
            if accepted and agent.worker_instance_id == instance_id:
                self._wait_profile(agent, ad, launch_mode=launch_mode)
        return _agent_message(
            "HEARTBEAT",
            context_id=None if agent is None else agent.context_id,
            metadata={
                MetaKeys.KIND: "heartbeat_ack",
                MetaKeys.AGENT: agent_name,
                MetaKeys.ACCEPTED: accepted,
            },
        )

    def _result(
        self,
        task: TaskRecord,
        agent: AgentRecord,
        summary: str,
        metadata: dict[str, Any],
    ) -> Task:
        _require_schema_version(metadata)
        operation_id = _require_operation_id(metadata)
        result_dict = _require_result(metadata)
        result_size = _json_size_bytes(result_dict)
        if result_size > MAX_TYPED_RESULT_BYTES:
            raise PayloadTooLargeError(
                f"typed result is {result_size} bytes; maximum is "
                f"{MAX_TYPED_RESULT_BYTES} bytes. Store work product in GitHub and "
                "submit only references and compact metadata."
            )

        if not result_dict.get("summary") and summary:
            result_dict["summary"] = summary

        typed_result: TaskResult
        try:
            if task.role in RESULT_MODELS:
                typed_result = RESULT_MODELS[TaskRole(task.role)].model_validate(result_dict)
            elif "outcome" in result_dict:
                typed_result = ImplementerResult.model_validate(result_dict)
            elif "verdict" in result_dict:
                typed_result = ReviewerResult.model_validate(result_dict)
            else:
                raise ValueError(
                    "result must specify 'outcome' or 'verdict'; read get_role_guide for your "
                    "assigned role before retrying submit_result"
                )
        except ValidationError as exc:
            raise ResultValidationError(
                f"{_first_error(exc)}. Check the result shape in your assigned role guide"
            ) from exc
        except ValueError as exc:
            raise ResultValidationError(str(exc)) from exc

        payload_hash = _hash_payload(
            {
                "intent": "result",
                "task_id": task.id,
                "result": typed_result.model_dump(mode="json"),
            }
        )

        try:
            resp_json, _ = self.store.submit_result(
                task.id,
                agent.name,
                typed_result,
                operation_id=operation_id,
                payload_hash=payload_hash,
                response_builder=lambda finished: json.dumps(
                    _task_object(finished, agent.context_id).model_dump(
                        mode="json", exclude_none=True
                    )
                ),
            )
        except ValueError as exc:
            raise ResultValidationError(str(exc)) from exc
        return Task.model_validate(json.loads(resp_json))

    # -- message/stream -----------------------------------------------------

    def _stream(
        self,
        request_id: RequestId,
        params: MessageSendParams,
        *,
        grant_session: GrantSessionRecord | None = None,
    ) -> Response:
        message = params.message
        metadata = _metadata(message)
        agent = self._resolve_agent(message, metadata, grant_session=grant_session)
        timeout_s = self._timeout(agent, metadata)

        if message.task_id is not None:
            if metadata.get(MetaKeys.KIND) != "question":
                raise _invalid(
                    f"a streaming call on a task must be metadata.{MetaKeys.KIND}=question"
                )
            task = self._owned_task(message.task_id, agent)
            question = _text(message)
            if not question:
                raise _invalid("a question needs text")
            # The task is parked and Alice is notified before the response body
            # opens, so a client that disconnects still leaves the question with
            # her rather than losing it with the stream.
            question_id = self.store.open_question(
                task.id, agent.name, question, message.message_id
            )
            return self._streaming(
                self._reply_stream(
                    request_id, task, agent, question_id, timeout_s, message.message_id
                )
            )

        if _text(message).upper() != NEXT_TEXT:
            raise _invalid(f"a streaming call with no taskId must be the {NEXT_TEXT} poll")
        return self._streaming(self._assignment_stream(request_id, agent, timeout_s))

    def _streaming(self, body: AsyncIterator[bytes]) -> StreamingResponse:
        return StreamingResponse(body, media_type=SSE_MEDIA_TYPE, headers=SSE_HEADERS)

    async def _assignment_stream(
        self, request_id: RequestId, agent: AgentRecord, timeout_s: float
    ) -> AsyncIterator[bytes]:
        with self.store.worker_hold(
            agent.name, agent.worker_instance_id, "await_assignment", timeout_s
        ):
            try:
                outcome = await self.store.await_assignment(
                    agent.context_id, timeout_s, worker_instance_id=agent.worker_instance_id
                )
            except ConflictError as exc:
                yield _sse(
                    JSONRPCErrorResponse(
                        id=request_id, error=InvalidRequestError(message=str(exc))
                    ).model_dump(mode="json", exclude_none=True)
                )
                return
        if isinstance(outcome, Released):
            note_a2a(outcome="release")
            yield _sse(
                _success_body(
                    request_id,
                    _agent_message(
                        "RELEASED",
                        context_id=agent.context_id,
                        metadata={MetaKeys.KIND: "release", MetaKeys.RELEASE: True},
                    ),
                )
            )
            return
        if isinstance(outcome, dict):
            note_a2a(outcome="closeout_requested")
            closeout_metadata: dict[str, Any] = {
                MetaKeys.KIND: "closeout_requested",
                MetaKeys.CLOSEOUT_REQUESTED: True,
                MetaKeys.RUN_ID: outcome["run_id"],
                MetaKeys.CLOSEOUT_DEADLINE: outcome["deadline"],
            }
            if isinstance(outcome.get("closeout_context"), dict):
                closeout_metadata[MetaKeys.CLOSEOUT_CONTEXT] = outcome["closeout_context"]
            yield _sse(
                _success_body(
                    request_id,
                    _agent_message(
                        outcome["instructions"],
                        context_id=agent.context_id,
                        metadata=closeout_metadata,
                    ),
                )
            )
            return
        if outcome is None:
            note_a2a(outcome="timeout")
            yield _sse(_success_body(request_id, self._timeout_message(agent.context_id)))
            return
        note_a2a(outcome="assignment", task_id=outcome.id)
        yield _sse(_success_body(request_id, _task_object(outcome, agent.context_id)))

    async def _reply_stream(
        self,
        request_id: RequestId,
        task: TaskRecord,
        agent: AgentRecord,
        question_id: int,
        timeout_s: float,
        sent_as: str,
    ) -> AsyncIterator[bytes]:
        with self.store.worker_hold(
            agent.name, agent.worker_instance_id, "ask_orchestrator", timeout_s
        ):
            try:
                reply = await self.store.await_reply(
                    task.id, question_id, timeout_s, worker_instance_id=agent.worker_instance_id
                )
            except ConflictError as exc:
                yield _sse(
                    JSONRPCErrorResponse(
                        id=request_id, error=InvalidRequestError(message=str(exc))
                    ).model_dump(mode="json", exclude_none=True)
                )
                return
        current = self.store.get_task(task.id)
        if current is not None and current.state in (
            TaskState.CANCELED,
            TaskState.FAILED,
            TaskState.COMPLETED,
        ):
            note_a2a(outcome="task_ended")
            note = str((current.result or {}).get("summary", current.state.value))
            status_message = _agent_message(
                note,
                context_id=agent.context_id,
                task_id=current.id,
                metadata={MetaKeys.KIND: "state_override", MetaKeys.STATE: current.state.value},
            )
            yield _sse(
                _success_body(
                    request_id,
                    _task_object(current, agent.context_id, status_message=status_message),
                )
            )
            return
        if reply is None:
            note_a2a(outcome="timeout")
            yield _sse(
                _success_body(
                    request_id,
                    self._timeout_message(agent.context_id, task.id, sent_as),
                )
            )
            return
        note_a2a(outcome="reply")
        yield _sse(_success_body(request_id, _stored_message(reply)))

    def _timeout_message(
        self, context_id: str, task_id: str | None = None, sent_as: str | None = None
    ) -> A2AMessage:
        """Tell the worker the hold elapsed; the guide says to call again.

        A retried question has to carry the message id it was first asked
        under, so the marker names it rather than leaving the caller to
        remember: an answer Alice gave in the gap is only reachable through the
        original question.
        """

        metadata: dict[str, Any] = {MetaKeys.KIND: "timeout", MetaKeys.TIMEOUT: True}
        if sent_as is not None:
            metadata[MetaKeys.RETRY_AS_MESSAGE_ID] = sent_as
        return _agent_message(
            "TIMEOUT",
            context_id=context_id,
            task_id=task_id,
            metadata=metadata,
        )

    def _timeout(self, agent: AgentRecord, metadata: Mapping[str, Any]) -> float:
        requested = metadata.get(MetaKeys.TIMEOUT_S)
        if requested is not None and (
            not isinstance(requested, int | float)
            or isinstance(requested, bool)
            or not 0 <= requested < math.inf
        ):
            raise _invalid(f"metadata.{MetaKeys.TIMEOUT_S} must be finite non-negative seconds")
        profile = self._wait_profile(
            agent,
            self._wait_advertisement(metadata),
            launch_mode=self._harness_mode(metadata),
        )
        return self.settings.bounded_wait(requested, max_hold_s=profile.max_hold_s)

    # -- tasks/get and tasks/cancel ----------------------------------------

    def _get_task(self, params: TaskQueryParams) -> Task:
        record = self.store.get_task(params.id)
        if record is None:
            raise ProtocolError(TaskNotFoundError())
        history = [
            _stored_message(message)
            for message in self.store.task_history(params.id, params.history_length)
        ]
        return _task_object(record, self.store.task_context_id(record.id), history)

    def _cancel_task(self, params: TaskIdParams) -> Task:
        record = self.store.get_task(params.id)
        if record is None:
            raise ProtocolError(TaskNotFoundError())
        try:
            canceled = self.store.cancel_task(params.id)
        except ConflictError as exc:
            raise ProtocolError(TaskNotCancelableError(message=str(exc))) from exc
        return _task_object(canceled, self.store.task_context_id(canceled.id))

    # -- shared lookups -----------------------------------------------------

    def _resolve_agent(
        self,
        message: A2AMessage,
        metadata: Mapping[str, Any],
        *,
        grant_session: GrantSessionRecord | None = None,
    ) -> AgentRecord:
        """Identify the caller by its context id, falling back to its name."""

        if message.context_id:
            agent = self.store.agent_by_context(message.context_id)
            if agent is None:
                raise _invalid(f"unknown contextId {message.context_id!r}; join first")
            if grant_session is not None and agent.name != grant_session.agent_name:
                raise _invalid("this grant session is scoped to a different agent")
            note_a2a(actor=agent.name)
            return self._require_current_instance(agent, metadata)
        name = metadata.get(MetaKeys.AGENT)
        if isinstance(name, str) and name.strip():
            agent = self.store.agent_by_name(name.strip())
            if agent is None:
                raise _invalid(f"unknown agent {name!r}; join first")
            if grant_session is not None and agent.name != grant_session.agent_name:
                raise _invalid("this grant session is scoped to a different agent")
            note_a2a(actor=agent.name)
            return self._require_current_instance(agent, metadata)
        raise _invalid(f"the message needs a contextId or metadata.{MetaKeys.AGENT}")

    def _require_current_instance(
        self, agent: AgentRecord, metadata: Mapping[str, Any]
    ) -> AgentRecord:
        instance_id = _require_worker_instance_id(metadata)
        if instance_id != agent.worker_instance_id:
            raise _invalid(
                f"worker instance for agent {agent.name} has been superseded; "
                f"{SUPERSEDED_WORKER_RECOVERY}"
            )
        if agent.status.value == "lost":
            raise _invalid(f"agent {agent.name} is lost; join with a new worker instance")
        return agent

    def _owned_task(self, task_id: str, agent: AgentRecord) -> TaskRecord:
        task = self.store.get_task(task_id)
        if task is None:
            self.store.record_failed_task_call(agent)
            hint = self.store.held_task_hint(agent.name)
            raise ProtocolError(TaskNotFoundError(message=f"task {task_id} not found. {hint}."))
        if task.assignee != agent.name:
            self.store.record_failed_task_call(agent)
            hint = self.store.held_task_hint(agent.name)
            raise _invalid(f"task {task_id} is not assigned to {agent.name}. {hint}.")
        note_a2a(task_id=task.id)
        return task


def _validate(model: type[Any], payload: Any) -> Any:
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise ProtocolError(InvalidParamsError(message=_first_error(exc))) from exc


def _first_error(exc: ValidationError) -> str:
    first = exc.errors(include_input=False, include_context=False)[0]
    location = ".".join(str(part) for part in first["loc"])
    return f"{location}: {first['msg']}" if location else first["msg"]
