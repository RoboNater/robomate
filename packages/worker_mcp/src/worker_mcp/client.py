"""A2A HTTP client for worker MCP tools."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, get_args
from uuid import uuid4

import httpx
from agent_hub_common import (
    AGENT_HEADER,
    SCHEMA_VERSION,
    SHA_HEX_40_RE,
    UNKNOWN,
    AgentProfile,
    CloseoutResult,
    ImplementerResult,
    MetaKeys,
    ModelSource,
    RebaseResult,
    ReviewerResult,
    StandingRole,
    TaskResult,
    validate_agent_name,
)
from agent_hub_common.compatibility import installed_version, result_schema_fingerprint
from agent_hub_common.discovery import (
    HUB_ID_ENV,
    DiscoveryError,
    LocalHub,
    NoHubError,
    discover,
    entry_hub,
    find_hub,
    local_hub,
    resolve_checkout,
    select_hub,
    verify_local_hub,
)
from agent_hub_common.grants import parse_grant_token
from agent_hub_common.registry import check_healthz, live_entries, recorded_entries
from agent_hub_common.waits import (
    HTTP_MARGIN_S,
    declared_harness_mode,
    wait_profile_record,
)
from agent_hub_common.workspace import IDENTITY_FILE, canonical_workspace, read_identity

from .config import WorkerSettings
from .guide_pages import unchanged_guide_text
from .install_probe import source_identity
from .orchestrator import OrchestratorBridge
from .telemetry import (
    ROLE_SLUG_RE,
    GuideText,
    TelemetryLog,
    count_http_exchange,
    count_http_retry,
)

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})

#: #511: an unbound bridge must fail closed, not enumerate the machine's hubs
#: for an agent to pick one. Keep the leading phrase stable (#512 matches it to
#: stop resuming); name neither a hub URL nor a hub_id, and suggest no `hub=`.
NO_HUB_MESSAGE = (
    "this robomate bridge has no hub: its launcher gave none and its working "
    "directory {cwd} is not bound to one. Do not choose a hub yourself. "
    "Stop and report blocked to the operator."
)
HUB_OVERRIDE_MESSAGE = (
    "join(hub={hub}) names a different hub from the one this bridge's launcher "
    "selected; do not override it — report blocked"
)

# Local git probes answer at once; a hung child must fail fast rather than hold
# submit_result (same bound and stdin rule as discovery's git helper, #65/#301).
_GIT_CHECK_TIMEOUT_S = 10.0


def _git_probe(
    workspace: Path, *args: str, env: Mapping[str, str] | None = None
) -> tuple[int | None, str, str]:
    """Run one read-only git command; return (returncode, stdout, stderr).

    `returncode` is `None` when git could not be run at all (start error or
    timeout), which the workspace guard must not mistake for a non-Git folder.
    `env` carries per-client Git overrides (for example a synthetic fixture's
    `GIT_CEILING_DIRECTORIES`) without changing the process environment.
    """

    process_env = {**os.environ, **(dict(env) if env else {}), "LC_ALL": "C"}
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_CHECK_TIMEOUT_S,
            check=False,
            env=process_env,
        )
    except subprocess.TimeoutExpired:
        return None, "", f"git timed out after {_GIT_CHECK_TIMEOUT_S:g} s"
    except OSError as exc:
        return None, "", str(exc)
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace").strip(),
        proc.stderr.decode("utf-8", errors="replace").strip(),
    )


def _git_environment(settings_environ: Mapping[str, str] | None) -> dict[str, str] | None:
    """Per-client Git env overrides carried in WorkerSettings.environ."""

    ceiling = (settings_environ or {}).get("GIT_CEILING_DIRECTORIES")
    return {"GIT_CEILING_DIRECTORIES": ceiling} if ceiling is not None else None


def _workspace_has_git_metadata(workspace: Path, env: Mapping[str, str] | None = None) -> bool:
    """Whether the workspace or an ancestor before GIT_CEILING_DIRECTORIES has `.git`."""

    effective_env = {**os.environ, **(dict(env) if env else {})}
    ceilings: set[Path] = set()
    for raw in effective_env.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep):
        if raw:
            with suppress(OSError):
                ceilings.add(Path(raw).resolve())
    try:
        current = workspace.resolve()
    except OSError:
        return True
    for index, directory in enumerate((current, *current.parents)):
        try:
            resolved = directory.resolve()
        except OSError:
            return True
        if index > 0 and resolved in ceilings:
            return False
        try:
            os.lstat(directory / ".git")
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return False


class WorkerProtocolError(Exception):
    """Raised when the hub returns a JSON-RPC error or protocol failure."""

    def __init__(self, code: int | None, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class WorkerHubClient:
    """HTTP client communicating with the agent-hub over A2A and guide routes."""

    def __init__(
        self,
        settings: WorkerSettings,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self._external_client = http_client
        self._client: httpx.AsyncClient | None = http_client
        self.context_id: str | None = None
        self.standing_role: StandingRole | None = None
        self._joined: bool = False
        self._joined_via_grant: bool = False
        self._grant_hub_id: str | None = None
        self.orchestrator: OrchestratorBridge | None = None
        self.worker_instance_id = uuid4().hex
        advertisement = settings.wait_advertisement
        self.telemetry = TelemetryLog(
            settings.telemetry_log,
            agent=settings.agent_name,
            worker_instance_id=self.worker_instance_id,
            # The launcher's pin, when it gave one: records then name the hub a
            # launcher may accept a release record from (#705).
            hub_id=((settings.environ or {}).get(HUB_ID_ENV) or "").strip() or None,
            session_fields={
                # The address this worker dialed, to set beside the peer
                # address the hub recorded for it (#126).
                "hub_url": settings.hub_url,
                "harness": settings.profile.harness,
                "harness_version": settings.profile.harness_version,
                "provider": settings.profile.provider,
                "model": settings.profile.model,
                "model_source": settings.profile.model_source.value,
                "heartbeat_s": settings.heartbeat_s,
                "harness_mode": advertisement.mode if advertisement is not None else None,
                "client_budget_s": (
                    advertisement.client_budget_s if advertisement is not None else None
                ),
                "max_retries": settings.max_retries,
            },
        )
        self.current_task_id: str | None = None
        # Resolved workspace from the join response (#949 r1-1): explicit
        # HUB_WORKSPACE clones, hub worktrees and bridge cwd all land here.
        self.workspace_path: Path | None = None
        # Assigned branch per held task (#949): carried by await_assignment and
        # the join reattached_task, and checked by submit_result.
        self._task_branches: dict[str, str] = {}
        self._last_redelivered_task_id: str | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        # #1068: set when the hub releases this worker (await_assignment
        # returns release). The timer stops then, even if this MCP process
        # stays alive in an open terminal; a fresh join clears it and
        # restarts the timer release stopped.
        self._released: bool = False
        # Active pending question (question_text, message_id) per task (§4.1)
        self._pending_questions: dict[str, tuple[str, str]] = {}
        # Active pending result (result_dict, operation_id) per task (§ 4.1)
        self._pending_results: dict[str, tuple[dict[str, Any], str]] = {}
        self._pending_progress: dict[str, tuple[str, str]] = {}
        # Session-scoped guide copies by role (#22 Step 4): the full text last
        # delivered for each role, so a repeat fetch can ask conditionally.
        self._guide_cache: dict[str, GuideText] = {}
        # Mid-Task Circuit Breaker (runaway protection)
        self.consecutive_tool_failures: int = 0
        self.max_consecutive_failures: int = 3
        self.accumulated_task_credits: float = 0.0
        self.task_credit_cap: float = 20.0
        self.circuit_breaker_tripped: bool = False
        self.circuit_breaker_reason: str | None = None

    @property
    def is_joined(self) -> bool:
        return self._joined or bool(self.context_id)

    async def __aenter__(self) -> WorkerHubClient:
        if self._client is None and self.settings.hub_url:
            self._client = httpx.AsyncClient(
                base_url=self.settings.hub_url,
                headers={"Authorization": f"Bearer {self.settings.token}"},
            )
        self.start_heartbeat()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def close(self) -> None:
        await self.stop_heartbeat()
        if self.orchestrator is not None:
            await self.orchestrator.close()
        await self.detach()
        if self._external_client is None and self._client is not None:
            await self._client.aclose()
            self._client = None
        self.telemetry.emit("session_stopped")

    def start_heartbeat(self) -> None:
        """Start the process-level heartbeat timer once."""

        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(), name=f"worker-heartbeat-{self.settings.agent_name}"
            )

    async def stop_heartbeat(self) -> None:
        task = self._heartbeat_task
        self._heartbeat_task = None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.heartbeat_s)
            if self.context_id is None:
                continue
            try:
                accepted = await self.heartbeat()
                self.telemetry.emit(
                    "heartbeat",
                    phase="success",
                    accepted=accepted,
                    current_task_id=self.current_task_id,
                    hub_url=self.settings.hub_url,
                )
            except Exception as exc:
                # The normal request retry policy has already been exhausted;
                # keep worker MCP alive so the next timer tick can recover.
                self.telemetry.emit(
                    "heartbeat",
                    phase="error",
                    error_type=type(exc).__name__,
                    error=str(exc)[:500],
                    current_task_id=self.current_task_id,
                    hub_url=self.settings.hub_url,
                )
                logger.exception("Background heartbeat failed")

    async def detach(self) -> None:
        """Tell the hub this instance is stopping, so a successor can check in at once.

        Best effort: the hub keeps the agent's status and task, and still
        declares it lost if no successor checks in within its lost window (#115).
        """

        if self.context_id is None:
            return
        try:
            accepted = await self.heartbeat(detach=True)
        except Exception as exc:
            self.telemetry.emit("detach", phase="error", error_type=type(exc).__name__)
            logger.warning("Could not detach from the hub: %s", exc)
            return
        self.telemetry.emit("detach", phase="success", accepted=accepted)

    async def heartbeat(self, *, detach: bool = False) -> bool:
        """Send one timer heartbeat; stale instances receive an ignored ack.

        With ``detach`` it is this instance's last message instead (#115).
        """

        if self.context_id is None:
            raise RuntimeError("Worker has not joined yet; call join first")
        if self._released and not detach:
            # #1068: after release this instance sends no more (periodic)
            # heartbeats — a fresh join clears the flag. Report the ignored
            # ack a stale instance receives, without contacting the hub.
            # The one-shot shutdown detach at close is exempt: it is this
            # bridge's last word (#115), not a timer heartbeat, and the hub
            # accounting replay counts it.
            return False
        metadata: dict[str, Any] = {
            MetaKeys.KIND: "heartbeat",
            MetaKeys.AGENT: self.settings.agent_name,
            MetaKeys.WORKER_INSTANCE_ID: self.worker_instance_id,
            MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
        }
        if detach:
            metadata[MetaKeys.DETACH] = True
        else:
            metadata.update(self._wait_advertisement_metadata())
            metadata.update(self._harness_mode_metadata())
        if self.current_task_id is not None:
            metadata[MetaKeys.CURRENT_TASK_ID] = self.current_task_id
        result = await self._post_rpc(
            "message/send",
            {
                "message": {
                    "messageId": uuid4().hex,
                    "contextId": self.context_id,
                    "role": "user",
                    "parts": [{"kind": "text", "text": "HEARTBEAT"}],
                    "metadata": metadata,
                }
            },
        )
        if not isinstance(result, dict):
            raise WorkerProtocolError(None, "heartbeat response was not a dict")
        return (result.get("metadata") or {}).get(MetaKeys.ACCEPTED) is True

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.settings.token:
            headers["Authorization"] = f"Bearer {self.settings.token}"
        # Names the caller of the identity-less guide route for the hub's
        # call accounting (#78); the hub counts it only for a registered agent.
        if self.settings.agent_name.isascii() and self.settings.agent_name:
            headers["X-Hub-Agent"] = self.settings.agent_name
        return headers

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.settings.hub_url,
                headers={"Authorization": f"Bearer {self.settings.token}"},
            )
        return self._client

    async def _request_with_retry(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        client = self._ensure_client()
        attempts = 0
        req_headers = {**self._headers(), **dict(headers or {})}
        while True:
            try:
                response = await client.request(
                    method,
                    path,
                    json=json_body,
                    timeout=timeout,
                    headers=req_headers,
                )
                retryable = (
                    response.status_code in RETRYABLE_STATUS_CODES
                    and attempts < self.settings.max_retries
                )
                if retryable:
                    attempts += 1
                    count_http_exchange(response, retried=True)
                    delay = self.settings.backoff_factor_s * (2 ** (attempts - 1))
                    self.telemetry.emit(
                        "retry",
                        operation=f"{method} {path}",
                        attempt=attempts,
                        max_retries=self.settings.max_retries,
                        reason=f"http_{response.status_code}",
                        delay_s=delay,
                    )
                    logger.warning(
                        "Hub returned %s on %s %s; retrying in %.2fs (attempt %d/%d)",
                        response.status_code,
                        method,
                        path,
                        delay,
                        attempts,
                        self.settings.max_retries,
                    )
                    await asyncio.sleep(delay)
                    continue
                count_http_exchange(response)
                return response
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                if attempts < self.settings.max_retries:
                    attempts += 1
                    count_http_retry()
                    delay = self.settings.backoff_factor_s * (2 ** (attempts - 1))
                    self.telemetry.emit(
                        "retry",
                        operation=f"{method} {path}",
                        attempt=attempts,
                        max_retries=self.settings.max_retries,
                        reason=type(exc).__name__,
                        delay_s=delay,
                    )
                    logger.warning(
                        "Transport or timeout error (%s) on %s %s; retrying in %.2fs "
                        "(attempt %d/%d)",
                        type(exc).__name__,
                        method,
                        path,
                        delay,
                        attempts,
                        self.settings.max_retries,
                    )
                    await asyncio.sleep(delay)
                    continue
                exc.args = (
                    f"{type(exc).__name__}: hub transport failed; check the session with whoami "
                    "and ask the operator if the hub is still unreachable",
                )
                raise

    async def _post_rpc(self, method: str, params: dict[str, Any], *, path: str = "/a2a") -> Any:
        payload = {
            "jsonrpc": "2.0",
            "id": uuid4().hex,
            "method": method,
            "params": params,
        }
        response = await self._request_with_retry("POST", path, json_body=payload)
        if response.status_code >= 400:
            try:
                data = response.json()
                if isinstance(data, dict) and "error" in data:
                    err = data["error"]
                    code = err.get("code") if isinstance(err, dict) else None
                    msg = (
                        err.get("message", "Unknown JSON-RPC error")
                        if isinstance(err, dict)
                        else str(err)
                    )
                    raise WorkerProtocolError(code, msg)
            except (json.JSONDecodeError, ValueError):
                pass
            response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise WorkerProtocolError(None, "Hub response was not a JSON object")
        if "error" in data:
            err = data["error"]
            code = err.get("code") if isinstance(err, dict) else None
            msg = (
                err.get("message", "Unknown JSON-RPC error") if isinstance(err, dict) else str(err)
            )
            raise WorkerProtocolError(code, msg)
        return data.get("result")

    async def _stream_rpc(
        self,
        method: str,
        params: dict[str, Any],
        hold_timeout_s: float,
    ) -> Any:
        client = self._ensure_client()
        payload = {
            "jsonrpc": "2.0",
            "id": uuid4().hex,
            "method": method,
            "params": params,
        }
        # Client read timeout must comfortably exceed the requested server hold timeout
        client_timeout = hold_timeout_s + HTTP_MARGIN_S
        attempts = 0
        while True:
            response_started = False
            try:
                async with client.stream(
                    "POST",
                    "/a2a",
                    json=payload,
                    timeout=client_timeout,
                    headers=self._headers(),
                ) as response:
                    response_started = True
                    retryable = (
                        response.status_code in RETRYABLE_STATUS_CODES
                        and attempts < self.settings.max_retries
                    )
                    if retryable:
                        attempts += 1
                        # Read the retried body so its bytes count too.
                        await response.aread()
                        count_http_exchange(response, retried=True)
                        delay = self.settings.backoff_factor_s * (2 ** (attempts - 1))
                        self.telemetry.emit(
                            "retry",
                            operation=method,
                            attempt=attempts,
                            max_retries=self.settings.max_retries,
                            reason=f"http_{response.status_code}",
                            delay_s=delay,
                        )
                        logger.warning(
                            "Hub returned %s on stream; retrying in %.2fs (attempt %d/%d)",
                            response.status_code,
                            delay,
                            attempts,
                            self.settings.max_retries,
                        )
                        await asyncio.sleep(delay)
                        continue
                    # Counted however the body ends: a result, an error or a
                    # closed stream all cost the bytes read so far.
                    try:
                        if response.status_code >= 400:
                            content = await response.aread()
                            try:
                                data = json.loads(content)
                                if isinstance(data, dict) and "error" in data:
                                    err = data["error"]
                                    code = err.get("code") if isinstance(err, dict) else None
                                    msg = (
                                        err.get("message", "Unknown JSON-RPC error")
                                        if isinstance(err, dict)
                                        else str(err)
                                    )
                                    raise WorkerProtocolError(code, msg)
                            except (json.JSONDecodeError, ValueError):
                                pass
                            response.raise_for_status()
                        content_type = response.headers.get("content-type", "")
                        if "text/event-stream" not in content_type:
                            content = await response.aread()
                            try:
                                data = json.loads(content)
                            except Exception as exc:
                                raw = content.decode("utf-8", errors="replace")[:200]
                                raise WorkerProtocolError(
                                    None,
                                    "Hub returned non-SSE response; report the unexpected "
                                    "streaming response to the operator",
                                ) from exc
                            if isinstance(data, dict) and "error" in data:
                                err = data["error"]
                                code = err.get("code") if isinstance(err, dict) else None
                                msg = (
                                    err.get("message", "Unknown JSON-RPC error")
                                    if isinstance(err, dict)
                                    else str(err)
                                )
                                raise WorkerProtocolError(code, msg)
                            if isinstance(data, dict) and "result" in data:
                                return data["result"]
                            raise WorkerProtocolError(
                                None,
                                "Hub returned unexpected non-streaming response; report the "
                                "protocol mismatch to the operator",
                            )

                        async for line in response.aiter_lines():
                            line = line.strip()
                            if line.startswith("data:"):
                                raw = line.removeprefix("data:").strip()
                                if not raw:
                                    continue
                                data = json.loads(raw)
                                if not isinstance(data, dict):
                                    raise WorkerProtocolError(
                                        None,
                                        "SSE chunk was not a JSON object; report the malformed "
                                        "stream to the operator",
                                    )
                                if "error" in data:
                                    err = data["error"]
                                    code = err.get("code") if isinstance(err, dict) else None
                                    msg = (
                                        err.get("message", "Unknown JSON-RPC error")
                                        if isinstance(err, dict)
                                        else str(err)
                                    )
                                    raise WorkerProtocolError(code, msg)
                                return data.get("result")
                        raise WorkerProtocolError(
                            None,
                            "SSE stream closed without delivering a data event; retry the same "
                            "wait and report persistent disconnects to the operator",
                        )
                    finally:
                        count_http_exchange(response)
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                # Once a hold starts, a dropped response must return to the caller.
                # Replaying it could silently start another 30-minute wait (#559).
                if not response_started and attempts < self.settings.max_retries:
                    attempts += 1
                    count_http_retry()
                    delay = self.settings.backoff_factor_s * (2 ** (attempts - 1))
                    self.telemetry.emit(
                        "retry",
                        operation=method,
                        attempt=attempts,
                        max_retries=self.settings.max_retries,
                        reason=type(exc).__name__,
                        delay_s=delay,
                    )
                    logger.warning(
                        "Transport or timeout error (%s) on stream; retrying in %.2fs "
                        "(attempt %d/%d)",
                        type(exc).__name__,
                        delay,
                        attempts,
                        self.settings.max_retries,
                    )
                    await asyncio.sleep(delay)
                    continue
                exc.args = (
                    f"{type(exc).__name__}: hub transport failed; check the session with whoami "
                    "and ask the operator if the hub is still unreachable",
                )
                raise

    def _guard_hub_override(
        self, hub: str, pinned_id: str, pinned_url: str, env: Mapping[str, str]
    ) -> None:
        """Refuse an agent's `hub=` that would redirect a launcher-pinned bridge (#511)."""

        try:
            selected = select_hub(hub, env)
        except DiscoveryError:
            raise DiscoveryError(HUB_OVERRIDE_MESSAGE.format(hub=hub)) from None
        if pinned_id:
            same = selected.hub_id == pinned_id
        else:
            same = selected.url.rstrip("/") == pinned_url.rstrip("/")
        if not same:
            raise DiscoveryError(HUB_OVERRIDE_MESSAGE.format(hub=hub))

    def _may_select_hub(self, cwd: Path) -> bool:
        """Whether this bridge honours an agent-chosen `join(hub=...)` (#526).

        Only the operator's opt-in lets an unbound bridge pick a hub from the
        machine registry. A bound bridge keeps the #525 behaviour: the agent is
        the party least able to know which run it belongs to, but the operator's
        binding already answers that, and a broken binding keeps its own cause.
        """

        if self.settings.allow_hub_selection:
            return True
        try:
            # Same order and NoHubError as _bind_hub's discovery, but without
            # the liveness round-trip: the gate only classifies the bridge.
            find_hub(cwd, self.settings.environ, list_hubs=False)
        except NoHubError:
            return False
        except DiscoveryError:
            # A binding, pin or configured hub that is down, stale or
            # misconfigured has a real diagnostic (#511 r1-1); only the
            # genuinely unbound bridge is gated here.
            return True
        return True

    async def _post_grant_redeem(
        self, url: str | None, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        """POST /join-grants/redeem without sending any hub bearer token."""

        if self._external_client is not None:
            response = await self._external_client.post(
                "/join-grants/redeem",
                json=body,
                headers={"Authorization": ""},
            )
        else:
            assert url is not None
            async with httpx.AsyncClient(base_url=url, timeout=15.0) as anon:
                response = await anon.post("/join-grants/redeem", json=body)
        try:
            data = response.json()
        except ValueError:
            data = {}
        return response.status_code, data if isinstance(data, dict) else {}

    async def _redeem_join_grant(
        self,
        raw_grant: str,
        name: str,
        role: str,
        *,
        takeover: bool,
        hub: str | None,
    ) -> dict[str, Any]:
        """Redeem an operator-issued join grant for an in-memory session token (#809).

        Never reads the hub's bearer token file. A pinned or bound bridge only
        contacts its pinned/bound hub and refuses grants for other hubs without
        naming any other hub.
        """

        try:
            parsed = parse_grant_token(raw_grant)
        except ValueError as exc:
            raise DiscoveryError(str(exc)) from None

        if self._grant_hub_id is not None and (
            parsed.hub_id is not None and parsed.hub_id != self._grant_hub_id
        ):
            raise DiscoveryError(
                "join grant is for a different hub than the one this bridge is already bound to; "
                "do not override it — ask the operator to start a fresh session"
            )

        env = self.settings.environ or {}
        cwd = self.settings.cwd or Path.cwd()
        pinned_id = (env.get(HUB_ID_ENV) or "").strip()
        pinned_url = (env.get("ROBOMATE_HUB_URL") or "").strip()
        pinned = bool(pinned_id or pinned_url)
        bound_local: LocalHub | None = None
        if not pinned:
            with suppress(DiscoveryError):
                checkout, _ = resolve_checkout(cwd)
                bound_local = local_hub(checkout)

        body = {
            "grant": parsed.normalized,
            "name": name,
            "role": role,
            "takeover": takeover,
        }

        target_url: str | None = None
        redeemed: dict[str, Any] | None = None

        if pinned:
            if hub is not None:
                self._guard_hub_override(hub, pinned_id, pinned_url, env)
            if pinned_id and parsed.hub_id is not None and parsed.hub_id != pinned_id:
                raise DiscoveryError(
                    "join grant is for a different hub than the one this bridge's launcher "
                    "pinned; do not override it — ask the operator to mint a grant for this "
                    "hub or join from an unbound session"
                )
            if pinned_url:
                if pinned_id:
                    health = check_healthz(pinned_url)
                    if health.hub_id != pinned_id:
                        raise DiscoveryError(
                            f"{HUB_ID_ENV} does not match the hub at the configured URL; "
                            "report blocked to the operator"
                        )
                target_url = pinned_url.rstrip("/")
            elif self._external_client is None:
                pinned_hub = select_hub(pinned_id, env, list_hubs=False)
                verify_local_hub(pinned_hub)
                target_url = pinned_hub.url.rstrip("/")
            else:
                target_url = str(self._external_client.base_url).rstrip("/")
            status_code, data = await self._post_grant_redeem(target_url, body)
            if status_code != 200:
                if data.get("error") == "unknown_grant":
                    raise DiscoveryError(
                        "join grant is not valid for this bridge's pinned hub (unknown or "
                        "issued for a different hub); ask the operator to mint a grant for "
                        "this hub"
                    )
                raise DiscoveryError(
                    str(data.get("message") or "join grant redemption was refused")
                )
            if pinned_id and data.get("hub_id") != pinned_id:
                raise DiscoveryError(
                    "join grant is for a different hub than the one this bridge's launcher "
                    "pinned; do not override it — report blocked to the operator"
                )
            redeemed = data
        elif bound_local is not None:
            if parsed.hub_id is not None and parsed.hub_id != bound_local.hub_id:
                raise DiscoveryError(
                    "join grant is for a different hub than the one this checkout is bound to; "
                    "ask the operator to mint a grant for this hub or join from an unbound "
                    "directory"
                )
            if self._external_client is None:
                verify_local_hub(bound_local)
                target_url = bound_local.url.rstrip("/")
            else:
                target_url = str(self._external_client.base_url).rstrip("/")
            status_code, data = await self._post_grant_redeem(target_url, body)
            if status_code != 200:
                if data.get("error") == "unknown_grant":
                    raise DiscoveryError(
                        "join grant is not valid for this checkout's bound hub (unknown or "
                        "issued for a different hub); ask the operator to mint a grant for "
                        "this hub"
                    )
                raise DiscoveryError(
                    str(data.get("message") or "join grant redemption was refused")
                )
            redeemed = data
        elif self._external_client is not None:
            target_url = str(self._external_client.base_url).rstrip("/")
            status_code, data = await self._post_grant_redeem(None, body)
            if status_code != 200:
                raise DiscoveryError(
                    str(data.get("message") or "join grant redemption was refused")
                )
            redeemed = data
        elif parsed.hub_id is not None:
            matches = [
                entry for entry in recorded_entries(env) if entry.get("hub_id") == parsed.hub_id
            ]
            if not matches:
                raise DiscoveryError(
                    "join grant refers to a hub that is not registered or not running on this "
                    "machine; ask the operator to verify the hub is up and mint a new grant"
                )
            try:
                local = entry_hub(matches[0])
                verify_local_hub(local)
            except DiscoveryError:
                raise DiscoveryError(
                    "join grant refers to a hub that is not currently reachable; ask the "
                    "operator to check that the hub is running and mint a new grant"
                ) from None
            target_url = local.url.rstrip("/")
            status_code, data = await self._post_grant_redeem(target_url, body)
            if status_code != 200:
                raise DiscoveryError(
                    str(data.get("message") or "join grant redemption was refused")
                )
            redeemed = data
        else:
            entries = live_entries(env)
            if not entries:
                raise DiscoveryError(
                    "join grant could not be redeemed because no live hub was found on this "
                    "machine; ask the operator to start the hub and mint a new grant"
                )
            specific_refusal: str | None = None
            for entry in entries:
                candidate_url = str(entry.get("url") or "").rstrip("/")
                if not candidate_url:
                    continue
                try:
                    status_code, data = await self._post_grant_redeem(candidate_url, body)
                except (httpx.TransportError, httpx.TimeoutException):
                    continue
                if status_code == 200:
                    target_url = candidate_url
                    redeemed = data
                    break
                if data.get("error") != "unknown_grant" and data.get("message"):
                    specific_refusal = str(data["message"])
            if redeemed is None:
                if specific_refusal is not None:
                    raise DiscoveryError(specific_refusal)
                raise DiscoveryError(
                    "join grant was not recognized by any running hub; check the code or ask "
                    "the operator to mint a new grant with robomate grant"
                )

        assert redeemed is not None and target_url is not None
        if hub is not None and not pinned:
            allowed_selectors = {
                str(redeemed.get("hub_id") or ""),
                str(redeemed.get("hub_name") or ""),
            }
            if hub.strip() not in allowed_selectors:
                raise DiscoveryError(
                    "join(hub=...) does not match the hub authorized by the join grant; "
                    "omit hub= when joining with a grant"
                )

        session_token = str(redeemed.get("session_token") or "")
        if not session_token:
            raise WorkerProtocolError(None, "grant redemption did not return a session token")
        if self._external_client is None and self._client is not None:
            await self._client.aclose()
            self._client = None
        self.settings = replace(
            self.settings,
            hub_url=target_url,
            token=session_token,
            token_file=None,
        )
        self._joined_via_grant = True
        self._grant_hub_id = str(redeemed.get("hub_id") or "") or None
        return redeemed

    async def _bind_hub(self, hub: str | None = None) -> None:
        if self._joined_via_grant:
            if hub is not None and self._grant_hub_id is not None and hub != self._grant_hub_id:
                raise DiscoveryError(HUB_OVERRIDE_MESSAGE.format(hub=hub))
            return
        env = self.settings.environ or {}
        pinned_id = (env.get(HUB_ID_ENV) or "").strip()
        pinned_url = (env.get("ROBOMATE_HUB_URL") or "").strip()
        pinned = bool(pinned_id or pinned_url)
        # A launcher pin is authoritative: resolve it even when a client was
        # injected (a test double); the pin supplies the endpoint and token.
        if (
            hub is not None
            or pinned
            or (not self.settings.hub_url and self._external_client is None)
        ):
            cwd = self.settings.cwd or Path.cwd()
            if hub is not None and pinned:
                self._guard_hub_override(hub, pinned_id, pinned_url, env)
                selector = None
            elif hub is not None:
                if not self._may_select_hub(cwd):
                    # #526: refuse with #511's fail-closed text so an agent
                    # cannot pick its run's hub from the machine registry.
                    raise DiscoveryError(NO_HUB_MESSAGE.format(cwd=cwd))
                selector = hub
            else:
                selector = None
            try:
                endpoint = discover(
                    cwd,
                    self.settings.environ,
                    selector=selector,
                    list_hubs=(hub is not None),
                )
            except NoHubError:
                # Fail closed only for the genuinely unbound case (no pin, URL
                # or binding). Any other discovery failure keeps its real cause:
                # a pinned/bound hub that is down or restarting must be diagnosed,
                # and #512's launcher must not strand the worker (review r1-1).
                if hub is None:
                    raise DiscoveryError(NO_HUB_MESSAGE.format(cwd=cwd)) from None
                raise
            if (
                self._external_client is None
                and self._client is not None
                and (self.settings.hub_url != endpoint.url or self.settings.token != endpoint.token)
            ):
                await self._client.aclose()
                self._client = None
            self.settings = replace(
                self.settings,
                hub_url=endpoint.url,
                token=endpoint.token,
                token_file=endpoint.token_file,
            )
        elif not self.settings.hub_url and self._external_client is not None:
            self.settings = replace(
                self.settings, hub_url=str(self._external_client.base_url).rstrip("/")
            )

    def profile(
        self,
        capabilities: list[str] | None = None,
        model: str | None = None,
        *,
        effort: str | None = None,
        harness: str | None = None,
    ) -> AgentProfile:
        """Combine the launcher's profile with what the agent declares.

        Declared capabilities add to the configured ones. A declared model is
        used as `model` only when the launcher names none: the launcher is the
        operator's statement of what runs, the agent's is its own belief (§3).
        It is reported as `declared_model` either way, so a stale `HUB_MODEL`
        leaves a trace instead of silently winning (#77).
        """

        configured = self.settings.profile
        declared_caps = (item.strip() for item in capabilities or [])
        merged = dict.fromkeys([*configured.capabilities, *(c for c in declared_caps if c)])
        declared_model = (model or "").strip() or UNKNOWN
        if configured.model_source is ModelSource.UNKNOWN and declared_model != UNKNOWN:
            resolved_model = declared_model
            resolved_model_source = ModelSource.DECLARED
        else:
            resolved_model = configured.model
            resolved_model_source = configured.model_source

        declared_effort = (effort or "").strip() or UNKNOWN
        if configured.effort_source is ModelSource.UNKNOWN and declared_effort != UNKNOWN:
            resolved_effort = declared_effort
            resolved_effort_source = ModelSource.DECLARED
        else:
            resolved_effort = configured.effort
            resolved_effort_source = configured.effort_source

        declared_harness = (harness or "").strip() or UNKNOWN
        resolved_harness_source: ModelSource
        if configured.harness != UNKNOWN:
            resolved_harness = configured.harness
            resolved_harness_source = (
                configured.harness_source
                if configured.harness_source is not ModelSource.UNKNOWN
                else ModelSource.ENV
            )
        elif declared_harness != UNKNOWN:
            resolved_harness = declared_harness
            resolved_harness_source = ModelSource.DECLARED
        else:
            resolved_harness = UNKNOWN
            resolved_harness_source = ModelSource.UNKNOWN

        return replace(
            configured,
            capabilities=tuple(merged),
            harness=resolved_harness,
            harness_source=resolved_harness_source,
            model=resolved_model,
            model_source=resolved_model_source,
            declared_model=declared_model,
            effort=resolved_effort,
            effort_source=resolved_effort_source,
        )

    def _wait_advertisement_metadata(self) -> dict[str, Any]:
        ad = self.settings.wait_advertisement
        return {MetaKeys.WAIT_ADVERTISEMENT: asdict(ad)} if ad is not None else {}

    def _harness_mode_metadata(self) -> dict[str, Any]:
        """The launch mode this bridge's environment declares (#775).

        Present only for a launched bridge: the launcher exports
        ``HUB_HARNESS_MODE``, while an installed MCP entry does not. An
        unusable value is omitted rather than refused, so a bridge without a
        budget does not newly fail its join.
        """

        mode = declared_harness_mode(self.settings.environ or {})
        return {MetaKeys.HARNESS_MODE: mode} if mode is not None else {}

    def _registration_metadata(self) -> dict[str, Any]:
        return (
            self._wait_advertisement_metadata()
            | self._harness_mode_metadata()
            | {
                MetaKeys.BRIDGE_VERSION: installed_version("worker-mcp"),
                MetaKeys.BRIDGE_SOURCE: source_identity(),
                MetaKeys.RESULT_SCHEMA_SHA256: result_schema_fingerprint(*get_args(TaskResult)),
            }
        )

    def _wait_profile(self, reported: Any) -> dict[str, Any]:
        effective = dict(reported) if isinstance(reported, dict) else {}
        limit = effective.get("max_hold_s", self.settings.default_wait_s)
        return effective | {"default_wait_s": min(self.settings.default_wait_s, limit)}

    async def join(
        self,
        name: str,
        role: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        harness: str | None = None,
        hub: str | None = None,
        takeover: bool = False,
        capabilities: list[str] | None = None,
        join_grant: str | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Register this worker by name and standing role and fetch its role guide (§5)."""

        clean_name = validate_agent_name(name.strip())
        clean_role = role.strip().lower()
        try:
            standing_role = StandingRole(clean_role)
        except ValueError as exc:
            allowed = ", ".join(r.value for r in StandingRole)
            raise ValueError(
                f"role must be one of {allowed}; use the standing role assigned by the operator"
            ) from exc
        if self.is_joined and (
            self.settings.agent_name != clean_name or self.standing_role != standing_role
        ):
            raise ValueError(
                "this bridge has already joined under another name or role; use whoami to check "
                "the session or ask the operator for the correct bridge"
            )

        grant_info: dict[str, Any] | None = None
        if join_grant is not None and join_grant.strip():
            grant_info = await self._redeem_join_grant(
                join_grant,
                clean_name,
                standing_role.value,
                takeover=takeover,
                hub=hub,
            )
        else:
            await self._bind_hub(hub)
        profile = self.profile(capabilities, model, effort=effort, harness=harness)

        bridge_cwd = (self.settings.cwd or Path.cwd()).resolve()
        env = self.settings.environ or {}
        adopt_workspace = bool(grant_info and grant_info.get("adopt_workspace"))
        adopted_metadata: dict[str, Any] = {}
        explicit_raw_env = (env.get("HUB_WORKSPACE") or "").strip()
        configured_workspace = self.settings.workspace
        detected_clone = False
        if adopt_workspace:
            # Resolve the live session's current checkout for operator-authorized
            # in-place adoption (#809).
            git_env = _git_environment(self.settings.environ)
            try:
                adopted_root, adopted_common = resolve_checkout(bridge_cwd)
            except DiscoveryError:
                resolved_workspace_path = bridge_cwd
                reported_workspace_path = str(bridge_cwd)
            else:
                resolved_workspace_path = adopted_root
                reported_workspace_path = str(adopted_root)
                adopted_metadata[MetaKeys.ADOPTED_GIT_COMMON_DIR] = str(adopted_common)
                code, branch_out, _ = _git_probe(
                    adopted_root, "rev-parse", "--abbrev-ref", "HEAD", env=git_env
                )
                if code == 0 and branch_out:
                    adopted_metadata[MetaKeys.ADOPTED_BRANCH] = branch_out
                code, head_out, _ = _git_probe(adopted_root, "rev-parse", "HEAD", env=git_env)
                if code == 0 and head_out:
                    adopted_metadata[MetaKeys.ADOPTED_HEAD_SHA] = head_out
                code, status_out, _ = _git_probe(
                    adopted_root, "status", "--porcelain", "--untracked-files=no", env=git_env
                )
                if code == 0:
                    adopted_metadata[MetaKeys.ADOPTED_DIRTY] = bool(status_out)
            adopted_metadata[MetaKeys.ADOPT_WORKSPACE] = True
            workspace_explicit = False
        else:
            # A provisioned remote clone is explicit even without HUB_WORKSPACE.
            # Detect from a subdirectory too; a malformed identity must be refused,
            # rather than silently creating a worktree on the remote hub host.
            if not explicit_raw_env and configured_workspace is None:
                with suppress(Exception):
                    root, git_dir = resolve_checkout(bridge_cwd)
                    if (git_dir / IDENTITY_FILE).exists() and (root / ".git").is_dir():
                        configured_workspace = root
                        detected_clone = True
            if explicit_raw_env:
                explicit_raw = explicit_raw_env
                workspace_explicit = True
            elif configured_workspace is not None:
                explicit_raw = str(configured_workspace)
                workspace_explicit = True
            else:
                explicit_raw = ""
                workspace_explicit = False
            if workspace_explicit:
                try:
                    canonical_path = canonical_workspace(explicit_raw).resolve()
                except Exception:
                    # An invalid explicit workspace is the hub's to refuse (r2-2
                    # on #244), not a bridge crash: send the raw path with no
                    # identity and let the hub name it. Clear any stale ID so a
                    # configured clone for another agent cannot authorize this join.
                    resolved_workspace_path = bridge_cwd
                    reported_workspace_path = explicit_raw
                    profile = replace(profile, workspace_id=None)
                else:
                    resolved_workspace_path = canonical_path
                    reported_workspace_path = str(canonical_path)
                    # Revalidate for the name passed to each join (r1-1 on #244).
                    try:
                        identity = read_identity(canonical_path, clean_name)
                        profile = replace(profile, workspace_id=identity["workspace_id"])
                    except Exception as exc:
                        if detected_clone:
                            raise ValueError(
                                f"detected clone identity "
                                f"{canonical_path / '.git' / IDENTITY_FILE} "
                                f"is invalid for agent {clean_name!r}; use the matching agent "
                                "name or a clone provisioned for this agent"
                            ) from exc
                        profile = replace(profile, workspace_id=None)
            else:
                resolved_workspace_path = bridge_cwd
                reported_workspace_path = str(bridge_cwd)
                if profile.workspace_id is None:
                    try:
                        identity = read_identity(resolved_workspace_path, clean_name)
                        profile = replace(profile, workspace_id=identity["workspace_id"])
                    except Exception:
                        pass

        if standing_role is StandingRole.ORCHESTRATOR:
            if self.orchestrator is None:
                self.orchestrator = OrchestratorBridge(
                    clean_name,
                    cwd=bridge_cwd,
                    http_client=self._ensure_client(),
                    auth_token=self.settings.token or None,
                )
            else:
                self.orchestrator.auth_token = self.settings.token or None
            self.orchestrator.name = clean_name
            self.orchestrator.default_wait_s = self.settings.default_wait_s
            self.orchestrator.harness_mode = declared_harness_mode(self.settings.environ or {})
            try:
                result = await self.orchestrator.register(
                    profile,
                    takeover=takeover,
                    workspace_path=reported_workspace_path,
                    workspace_explicit=workspace_explicit,
                    ad=self.settings.wait_advertisement,
                )
            except Exception:
                if grant_info is not None and not self.is_joined:
                    self._joined_via_grant = False
                    self._grant_hub_id = None
                    self.settings = replace(self.settings, hub_url="", token="", token_file=None)
                raise
            self.settings = replace(self.settings, agent_name=clean_name)
            # The records her later orchestrator calls leave carry her joined
            # name even when no AGENT_NAME pinned it before the join (#786 r1-1).
            self.telemetry.agent = clean_name
            self.standing_role = standing_role
            self._joined = True
            hub_path = result.get("workspace_path") or reported_workspace_path
            try:
                cwd_inside = bridge_cwd == Path(
                    str(hub_path)
                ).resolve() or bridge_cwd.is_relative_to(Path(str(hub_path)).resolve())
            except Exception:
                cwd_inside = False
            pinned_profile = dict(asdict(profile))
            for _key in ("model", "model_source", "effort", "effort_source"):
                if isinstance(result.get(_key), str) and result.get(_key):
                    pinned_profile[_key] = result.get(_key)
            if isinstance(result.get("workspace_id"), str):
                pinned_profile["workspace_id"] = result.get("workspace_id")
            # The hub still sends the inline guide for older bridges. Keep the
            # MCP join response bounded and direct this client to numbered pages.
            if not str(result.get("guide", "")).startswith("unchanged ("):
                result["guide"] = (
                    'Guide by reference: call get_role_guide(role="orchestrator", page=1) '
                    "and read every page before acting."
                )
            result["guide"] += (
                " Then call get_state. If no run is live and work is queued, call "
                "start_workflow() with no statement. Follow the guide's Operator abandonment "
                "procedure for an abandoned run. Do not end your turn until the workflow is done "
                "or that procedure calls for exit, unless a required hub tool is unavailable."
            )
            return result | {
                "workspace_path": str(hub_path),
                "workspace_id": result.get("workspace_id", profile.workspace_id),
                "cwd_inside_workspace": cwd_inside,
                "profile": pinned_profile,
                "wait_profile": self._wait_profile(result.get("wait_profile")),
            }

        self.settings = replace(self.settings, agent_name=clean_name)
        self.telemetry.agent = clean_name
        op_id = operation_id or uuid4().hex
        metadata: dict[str, Any] = {
            MetaKeys.AGENT: clean_name,
            MetaKeys.STANDING_ROLE: standing_role.value,
            MetaKeys.TAKEOVER: takeover,
            MetaKeys.CAPABILITIES: list(profile.capabilities),
            MetaKeys.HARNESS: profile.harness,
            MetaKeys.HARNESS_SOURCE: profile.harness_source.value,
            MetaKeys.HARNESS_VERSION: profile.harness_version,
            MetaKeys.PROVIDER: profile.provider,
            MetaKeys.MODEL: profile.model,
            MetaKeys.MODEL_SOURCE: profile.model_source.value,
            MetaKeys.DECLARED_MODEL: profile.declared_model,
            MetaKeys.EFFORT: profile.effort,
            MetaKeys.EFFORT_SOURCE: profile.effort_source.value,
            MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
            MetaKeys.OPERATION_ID: op_id,
            MetaKeys.WORKER_INSTANCE_ID: self.worker_instance_id,
            MetaKeys.WORKSPACE_EXPLICIT: workspace_explicit,
            MetaKeys.WORKSPACE_PATH: reported_workspace_path,
            **adopted_metadata,
            **self._registration_metadata(),
        }
        if profile.workspace_id is not None:
            metadata[MetaKeys.WORKSPACE_ID] = profile.workspace_id

        params = {
            "message": {
                "messageId": uuid4().hex,
                "role": "user",
                "parts": [{"kind": "text", "text": "READY"}],
                "metadata": metadata,
            }
        }
        try:
            result = await self._post_rpc("message/send", params)
        except Exception:
            if grant_info is not None and not self.is_joined:
                self._joined_via_grant = False
                self._grant_hub_id = None
                self.settings = replace(self.settings, hub_url="", token="", token_file=None)
            raise
        if not isinstance(result, dict):
            raise WorkerProtocolError(None, "join response was not a dict")
        res_meta = result.get("metadata") or {}
        context_id = result.get("contextId") or res_meta.get("contextId")
        if not context_id or not isinstance(context_id, str):
            raise WorkerProtocolError(None, "join response did not contain contextId")
        self.context_id = context_id
        self.standing_role = standing_role
        self._joined = True
        # #1068: a fresh check-in after release may heartbeat again, so
        # restart the timer release stopped. A first join needs no restart:
        # __aenter__ already started it when this bridge has one.
        rejoining = self._released
        self._released = False
        if rejoining:
            self.start_heartbeat()
        # #852: the durable record of the negotiated wait profile. It names all
        # four fields and records whether the status warning condition holds, so
        # a post-run review can find a degraded join; an explicit join without a
        # launch mode records it as unknown.
        self.telemetry.emit(
            "join",
            **wait_profile_record(
                res_meta.get(MetaKeys.WAIT_PROFILE),
                launch_mode=declared_harness_mode(self.settings.environ or {}),
            ),
        )
        reattached_task = res_meta.get(MetaKeys.REATTACHED_TASK)
        if isinstance(reattached_task, dict) and reattached_task.get("task_id"):
            self.current_task_id = str(reattached_task["task_id"])
            branch = reattached_task.get("branch")
            if isinstance(branch, str) and branch:
                self._task_branches[self.current_task_id] = branch
        else:
            reattached_task = None
            self.current_task_id = None

        worker_guide = await self.get_role_guide_full("worker")
        worker_guide_sha256 = hashlib.sha256(worker_guide.encode("utf-8")).hexdigest()

        who = await self._request_with_retry("GET", "/whoami")
        who.raise_for_status()
        who_data = who.json()
        if not isinstance(who_data, dict):
            raise WorkerProtocolError(None, "GET /whoami did not return a JSON object")
        hub_summary = {
            "hub_id": who_data.get("hub_id"),
            "name": who_data.get("hub_name") or who_data.get("name"),
            "repository": who_data.get("repository"),
            "checkout": who_data.get("checkout"),
            "url": who_data.get("url") or who_data.get("hub") or self.settings.hub_url,
            "port": who_data.get("port"),
            "forge": who_data.get("forge"),
            "default_branch": who_data.get("default_branch"),
        }

        hub_workspace_path = res_meta.get(MetaKeys.WORKSPACE_PATH)
        hub_workspace_id = res_meta.get(MetaKeys.WORKSPACE_ID)
        hub_workspace_kind = res_meta.get(MetaKeys.WORKSPACE_KIND)
        hub_join_route = res_meta.get(MetaKeys.JOIN_ROUTE) or (
            "grant" if self._joined_via_grant else "bearer"
        )
        hub_start_from = res_meta.get(MetaKeys.START_FROM)
        # M2 Step 7b (#314): the join response carries `setup` and the applied
        # model/effort pins from the configuration layers.
        hub_setup_raw = res_meta.get(MetaKeys.SETUP)
        hub_setup = str(hub_setup_raw) if isinstance(hub_setup_raw, str) and hub_setup_raw else None
        hub_model_raw = res_meta.get(MetaKeys.MODEL)
        hub_model_source_raw = res_meta.get(MetaKeys.MODEL_SOURCE)
        hub_effort_raw = res_meta.get(MetaKeys.EFFORT)
        hub_effort_source_raw = res_meta.get(MetaKeys.EFFORT_SOURCE)
        final_model = (
            str(hub_model_raw)
            if isinstance(hub_model_raw, str) and hub_model_raw
            else profile.model
        )
        final_model_source = (
            str(hub_model_source_raw)
            if isinstance(hub_model_source_raw, str) and hub_model_source_raw
            else profile.model_source.value
        )
        final_effort = (
            str(hub_effort_raw)
            if isinstance(hub_effort_raw, str) and hub_effort_raw
            else profile.effort
        )
        final_effort_source = (
            str(hub_effort_source_raw)
            if isinstance(hub_effort_source_raw, str) and hub_effort_source_raw
            else profile.effort_source.value
        )
        final_workspace_path = (
            str(hub_workspace_path)
            if isinstance(hub_workspace_path, str) and hub_workspace_path
            else str(resolved_workspace_path)
        )
        self.workspace_path = Path(final_workspace_path)
        final_workspace_id = (
            str(hub_workspace_id)
            if isinstance(hub_workspace_id, str) and hub_workspace_id
            else profile.workspace_id
        )
        try:
            final_cwd_inside = bridge_cwd == Path(final_workspace_path).resolve() or (
                bridge_cwd.is_relative_to(Path(final_workspace_path).resolve())
            )
        except Exception:
            final_cwd_inside = False
        profile_dict = {
            "harness": profile.harness,
            "harness_source": profile.harness_source.value,
            "harness_version": profile.harness_version,
            "provider": profile.provider,
            "model": final_model,
            "model_source": final_model_source,
            "effort": final_effort,
            "effort_source": final_effort_source,
            "declared_model": profile.declared_model,
            "capabilities": list(profile.capabilities),
            "workspace_id": final_workspace_id,
        }

        return {
            "status": "registered",
            "next_call": "await_assignment",
            "turn_instruction": (
                # Kept in sync with the standard-library launcher by test_worker_tools.
                "Call await_assignment without timeout_s next. Every reply must contain "
                "a tool call until await_assignment returns release: true. If you wait for CI "
                "or other work, wait in the foreground. Do not end your turn until "
                "await_assignment returns release: true."
            ),
            "agent": clean_name,
            "role": standing_role.value,
            "standing_role": standing_role.value,
            "context_id": self.context_id,
            "worker_instance_id": self.worker_instance_id,
            "hub": hub_summary,
            "workspace_path": final_workspace_path,
            "workspace_id": final_workspace_id,
            "workspace_kind": hub_workspace_kind,
            "join_route": hub_join_route,
            **(
                {"start_from": str(hub_start_from)}
                if isinstance(hub_start_from, str) and hub_start_from
                else {}
            ),
            "cwd_inside_workspace": final_cwd_inside,
            "setup": hub_setup,
            "profile": profile_dict,
            "wait_profile": self._wait_profile(res_meta.get(MetaKeys.WAIT_PROFILE)),
            "bridge_compatibility": res_meta.get(MetaKeys.BRIDGE_COMPATIBILITY),
            "role_guide": (
                f'Guide by reference: call get_role_guide(role="{standing_role.value}") '
                "on assignment."
            ),
            "guide": worker_guide,
            "guide_sha256": worker_guide_sha256,
            "reattached_task": reattached_task,
        }

    async def whoami(self) -> dict[str, Any]:
        """Return the connected hub's identity and this bridge's join state (§5)."""

        if not self.is_joined:
            hub_summary: dict[str, Any] | None = None
            try:
                await self._bind_hub()
                response = await self._request_with_retry("GET", "/whoami")
                if response.status_code == 200:
                    who_data = response.json()
                    if isinstance(who_data, dict):
                        hub_summary = {
                            "hub_id": who_data.get("hub_id"),
                            "name": who_data.get("hub_name") or who_data.get("name"),
                            "repository": who_data.get("repository"),
                            "checkout": who_data.get("checkout"),
                            "url": (
                                who_data.get("url") or who_data.get("hub") or self.settings.hub_url
                            ),
                            "port": who_data.get("port"),
                            "forge": who_data.get("forge"),
                            "default_branch": who_data.get("default_branch"),
                        }
            except Exception as exc:
                return {
                    "joined": False,
                    "hub": None,
                    "discovery_error": str(exc),
                    "token_file": str(self.settings.token_file)
                    if self.settings.token_file
                    else None,
                }
            return {
                "joined": False,
                "hub": hub_summary,
                "token_file": str(self.settings.token_file) if self.settings.token_file else None,
            }

        await self._bind_hub()
        headers = {AGENT_HEADER: self.settings.agent_name} if self.settings.agent_name else None
        response = await self._request_with_retry("GET", "/whoami", headers=headers)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise WorkerProtocolError(None, "whoami response was not a dict")
        return {
            **data,
            "joined": self.is_joined,
            "agent_name": self.settings.agent_name or None,
            "standing_role": self.standing_role.value if self.standing_role is not None else None,
            "context_id": self.context_id,
            "worker_instance_id": self.worker_instance_id,
            "token_file": str(self.settings.token_file) if self.settings.token_file else None,
        }

    def _clean_guide_role(self, role: str) -> str:
        clean_role = role.strip()
        if not ROLE_SLUG_RE.fullmatch(clean_role):
            raise ValueError(
                "role must be a slug matching [a-z][a-z0-9-]*; use the role from the assignment"
            )
        return clean_role

    async def _fetch_guide(self, clean_role: str, *, etag: str | None) -> httpx.Response:
        headers = {"If-None-Match": etag} if etag is not None else None
        response = await self._request_with_retry(
            "GET", f"/guides/{clean_role}.md", headers=headers
        )
        if response.status_code == 404:
            raise FileNotFoundError(
                "Role guide not found (404); use the assigned role or report the missing guide "
                "to the operator"
            )
        return response

    def _cache_guide(self, clean_role: str, response: httpx.Response) -> GuideText:
        """Cache a 200 guide body under its ETag digest (or its text digest)."""

        if response.status_code == 304:
            raise WorkerProtocolError(
                None,
                "hub returned 304 Not Modified without a cached guide digest; "
                "report the unexpected response to the operator",
            )
        response.raise_for_status()
        etag = response.headers.get("etag", "").strip().removeprefix("W/").strip('"')
        digest = (
            etag
            if re.fullmatch(r"[0-9a-f]{64}", etag)
            else hashlib.sha256(response.text.encode("utf-8")).hexdigest()
        )
        guide = GuideText(response.text, digest)
        self._guide_cache[clean_role] = guide
        return guide

    async def get_role_guide(self, role: str, force: bool = False) -> str:
        """Fetch role guidance markdown from GET /guides/{role}.md.

        With `force=False` (the default) and a copy already delivered this
        session, the fetch is conditional (`If-None-Match`): a 304 returns the
        compact `unchanged (<sha256>)` text instead of the full guide, and a
        200 (first fetch or an edited guide) returns the full text. `force=True`
        always fetches and returns the full text (#22 Step 4).
        """

        clean_role = self._clean_guide_role(role)
        cached = self._guide_cache.get(clean_role)
        if force or cached is None:
            return self._cache_guide(clean_role, await self._fetch_guide(clean_role, etag=None))
        response = await self._fetch_guide(clean_role, etag=f'"{cached.guide_sha256}"')
        if response.status_code == 304:
            return GuideText(
                unchanged_guide_text(clean_role, cached.guide_sha256), cached.guide_sha256
            )
        return self._cache_guide(clean_role, response)

    async def get_role_guide_full(
        self, role: str, *, force: bool = False, validate: bool = True
    ) -> GuideText:
        """Return the full guide text, validating the session copy first (#22 Step 4).

        `validate=False` serves the cached copy without contacting the hub
        (paged fetches past page 1); otherwise a conditional fetch confirms
        the copy (304) or replaces it (200). `force=True` always re-fetches.
        """

        clean_role = self._clean_guide_role(role)
        cached = self._guide_cache.get(clean_role)
        if cached is not None and not force:
            if not validate:
                return cached
            response = await self._fetch_guide(clean_role, etag=f'"{cached.guide_sha256}"')
            if response.status_code == 304:
                return cached
            return self._cache_guide(clean_role, response)
        return self._cache_guide(clean_role, await self._fetch_guide(clean_role, etag=None))

    async def get_operator_answer(self, question_id: int) -> dict[str, Any]:
        """Read one operator question and its answer from the hub's `/rpc` (#129).

        A read with the bearer token alone, so it needs no check-in and is safe
        to retry.
        """
        result = await self._post_rpc(
            "hub.operator_answer", {"question_id": question_id}, path="/rpc"
        )
        if not isinstance(result, dict):
            raise WorkerProtocolError(None, "hub.operator_answer response was not a dict")
        return result

    async def get_statement(self, sha256: str) -> dict[str, Any]:
        """Read a submitted statement of work verbatim by its SHA-256 (M2 Step 4, #241).

        A read with the bearer token alone, like `get_operator_answer`: the
        bytes are stored verbatim (CRLF and trailing newline preserved) and
        returned unchanged. Unknown SHA raises with code -32001.
        """
        result = await self._post_rpc("hub.get_statement", {"sha256": sha256}, path="/rpc")
        if not isinstance(result, dict):
            raise WorkerProtocolError(None, "hub.get_statement response was not a dict")
        return result

    async def submit_closeout_report(self, run_id: str, report: dict[str, Any]) -> dict[str, Any]:
        """Submit a retrospective over A2A, splitting UTF-8 JSON into bounded parts."""
        if not self.context_id:
            raise RuntimeError("Worker has not joined yet; call join first")
        from agent_hub_common import MAX_MESSAGE_PART_BYTES, MAX_TYPED_RESULT_BYTES

        report_json = json.dumps(report, ensure_ascii=False)
        if len(report_json.encode("utf-8")) > MAX_TYPED_RESULT_BYTES:
            raise ValueError(
                "closeout report exceeds 32 KiB; shorten the summary and use forge links for "
                "evidence"
            )
        wire = json.dumps({"run_id": run_id, "report": report}, ensure_ascii=False)
        # ensure_ascii accounts for escaping, including multi-byte characters.
        # 1 KiB chunks leave room for JSON escaping (at most 12x for non-BMP).
        parts = [{"kind": "text", "text": wire[i : i + 1024]} for i in range(0, len(wire), 1024)]
        if any(
            len(json.dumps(part, ensure_ascii=True).encode("utf-8")) > MAX_MESSAGE_PART_BYTES
            for part in parts
        ):
            raise ValueError("closeout message part exceeds 16 KiB")
        result = await self._post_rpc(
            "message/send",
            {
                "message": {
                    "messageId": uuid4().hex,
                    "contextId": self.context_id,
                    "role": "user",
                    "parts": parts,
                    "metadata": {
                        MetaKeys.KIND: "closeout_report",
                        MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
                        MetaKeys.WORKER_INSTANCE_ID: self.worker_instance_id,
                    },
                }
            },
        )
        return dict(json.loads("".join(part.get("text", "") for part in result.get("parts", []))))

    async def await_assignment(
        self, timeout_s: float | None = None, *, include_instructions: bool = False
    ) -> dict[str, Any]:
        """Poll the hub for the next task assignment, holding until assigned or released."""
        if not self.context_id:
            raise RuntimeError("Worker has not joined yet; call join first")
        hold_s = timeout_s if timeout_s is not None else self.settings.default_wait_s
        params = {
            "message": {
                "messageId": uuid4().hex,
                "contextId": self.context_id,
                "role": "user",
                "parts": [{"kind": "text", "text": "NEXT"}],
                "metadata": {
                    MetaKeys.TIMEOUT_S: hold_s,
                    **self._wait_advertisement_metadata(),
                    **self._harness_mode_metadata(),
                    MetaKeys.WORKER_INSTANCE_ID: self.worker_instance_id,
                },
            }
        }
        result = await self._stream_rpc("message/stream", params, hold_s)
        if not isinstance(result, dict):
            return {"timeout": True}
        metadata = result.get("metadata") or {}
        if metadata.get(MetaKeys.CLOSEOUT_REQUESTED) is True:
            return {
                "closeout_requested": True,
                "run_id": metadata[MetaKeys.RUN_ID],
                "deadline": metadata[MetaKeys.CLOSEOUT_DEADLINE],
                "instructions": "".join(part.get("text", "") for part in result.get("parts", [])),
            }
        if metadata.get(MetaKeys.RELEASE) is True:
            # #1068: stop the process-level timer now. An interactive
            # terminal (and this MCP process) may stay open long after
            # release; without this it heartbeats — and logs transport
            # errors once the hub is gone — indefinitely.
            self._released = True
            await self.stop_heartbeat()
            return {"release": True}
        if metadata.get(MetaKeys.TIMEOUT) is True:
            return {"timeout": True}

        # Assignment received (A2A Task object)
        task_id = result.get("id")
        role = metadata.get(MetaKeys.ROLE, "")
        status_msg = (result.get("status") or {}).get("message") or {}
        parts = status_msg.get("parts") or []
        instructions = ""
        for part in parts:
            if isinstance(part, dict) and "text" in part:
                instructions += part["text"]
            elif (
                isinstance(part, dict)
                and isinstance(part.get("root"), dict)
                and "text" in part["root"]
            ):
                instructions += part["root"]["text"]

        self.current_task_id = str(task_id) if task_id else None
        assignment: dict[str, Any] = {
            "task_id": str(task_id) if task_id else "",
            "role": str(role),
            "title": str(metadata.get(MetaKeys.TITLE, "")),
            "instructions": instructions,
        }
        pr_head_sha = metadata.get(MetaKeys.PR_HEAD_SHA)
        if isinstance(pr_head_sha, str) and pr_head_sha:
            assignment["pr_head_sha"] = pr_head_sha
        # Run identity travels with the assignment so the worker can cite it
        # and fetch the statement verbatim with `get_statement` (M2 Step 4, #9).
        run_id = metadata.get(MetaKeys.RUN_ID)
        if isinstance(run_id, str) and run_id:
            assignment["run_id"] = run_id
        statement_sha256 = metadata.get(MetaKeys.STATEMENT_SHA256)
        if isinstance(statement_sha256, str) and statement_sha256:
            assignment["statement_sha256"] = statement_sha256
        # Named run branch (M2 Step 7c, #315): `robomate/<hub>/<agent>/<label>`
        # named in the run's first implementer assignment and reused afterwards.
        branch = metadata.get(MetaKeys.BRANCH)
        if isinstance(branch, str) and branch:
            assignment["branch"] = branch
            if assignment["task_id"]:
                self._task_branches[assignment["task_id"]] = branch
        start_from = metadata.get(MetaKeys.START_FROM)
        if isinstance(start_from, str) and start_from:
            assignment["start_from"] = start_from
        context = metadata.get(MetaKeys.CLOSEOUT_CONTEXT)
        if isinstance(context, dict):
            assignment["closeout_context"] = context
        # Redelivery marker (#326): the hub returns the task the caller
        # already holds instead of timing out, flagged so the worker knows
        # it is not new work. Additive metadata; wire version stays 1.
        if metadata.get(MetaKeys.ALREADY_HELD) is True:
            assignment["already_held"] = True
        else:
            status_metadata = status_msg.get("metadata") or {}
            if status_metadata.get(MetaKeys.ALREADY_HELD) is True:
                assignment["already_held"] = True
        if assignment.get("already_held"):
            if self._last_redelivered_task_id == assignment["task_id"] and not include_instructions:
                # Compact only after this bridge delivered the full recovery
                # text. A restarted bridge surfaces all fields again (#351).
                return {key: assignment[key] for key in ("task_id", "title", "already_held")}
            self._last_redelivered_task_id = assignment["task_id"]
        else:
            self._last_redelivered_task_id = None
        return assignment

    async def report_progress(
        self,
        task_id: str,
        note: str,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Send a progress note to Alice."""
        if not self.context_id:
            raise RuntimeError("Worker has not joined yet; call join first")
        if operation_id is not None:
            op_id = operation_id
        else:
            pending = self._pending_progress.get(task_id)
            if pending is not None and pending[0] == note:
                op_id = pending[1]
            else:
                op_id = uuid4().hex
                self._pending_progress[task_id] = (note, op_id)
        params = {
            "message": {
                "messageId": uuid4().hex,
                "taskId": task_id,
                "contextId": self.context_id,
                "role": "user",
                "parts": [{"kind": "text", "text": note}],
                "metadata": {
                    MetaKeys.KIND: "progress",
                    MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
                    MetaKeys.OPERATION_ID: op_id,
                    MetaKeys.WORKER_INSTANCE_ID: self.worker_instance_id,
                },
            }
        }
        await self._post_rpc("message/send", params)
        self._pending_progress.pop(task_id, None)
        return {"ok": True, "note": note}

    async def ask_orchestrator(
        self,
        task_id: str,
        question: str,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Ask Alice a question, holding until answered, overridden, or timed out.

        Retries of the same question on a task reuse the original messageId (§4.1)
        so answers given in gaps are not lost. Asking a different question generates
        a new messageId.
        """
        if not self.context_id:
            raise RuntimeError("Worker has not joined yet; call join first")
        hold_s = timeout_s if timeout_s is not None else self.settings.default_wait_s

        # Re-use messageId if retrying the same question on this task
        pending = self._pending_questions.get(task_id)
        if pending is not None and pending[0] == question:
            message_id = pending[1]
        else:
            message_id = uuid4().hex
            self._pending_questions[task_id] = (question, message_id)

        params = {
            "message": {
                "messageId": message_id,
                "taskId": task_id,
                "contextId": self.context_id,
                "role": "user",
                "parts": [{"kind": "text", "text": question}],
                "metadata": {
                    MetaKeys.KIND: "question",
                    MetaKeys.TIMEOUT_S: hold_s,
                    **self._wait_advertisement_metadata(),
                    **self._harness_mode_metadata(),
                    MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
                    MetaKeys.WORKER_INSTANCE_ID: self.worker_instance_id,
                },
            }
        }
        result = await self._stream_rpc("message/stream", params, hold_s)
        if not isinstance(result, dict):
            return {"timeout": True}

        # Check for manual termination during question (§4.1)
        status = result.get("status") or {}
        state = status.get("state")
        status_msg = status.get("message") or {}
        msg_metadata = status_msg.get("metadata") or {}
        overridden = msg_metadata.get(MetaKeys.KIND) == "state_override" or state in (
            "canceled",
            "failed",
            "completed",
        )
        if overridden:
            self._pending_questions.pop(task_id, None)
            self.current_task_id = None
            task_result = (result.get("metadata") or {}).get(MetaKeys.RESULT)
            note = task_result.get("summary") if isinstance(task_result, dict) else None
            if not note:
                parts = status_msg.get("parts") or []
                note = parts[0].get("text") if parts and isinstance(parts[0], dict) else state
            return {
                "task_ended": True,
                "state": state,
                "note": note,
            }

        # Check for hold timeout (§4.1)
        res_metadata = result.get("metadata") or {}
        if res_metadata.get(MetaKeys.TIMEOUT) is True:
            # Preserve retry_as_message_id if provided by hub
            retry_id = res_metadata.get(MetaKeys.RETRY_AS_MESSAGE_ID, message_id)
            self._pending_questions[task_id] = (question, retry_id)
            return {"timeout": True}

        # Normal reply from Alice
        self._pending_questions.pop(task_id, None)
        parts = result.get("parts") or []
        reply_text = ""
        for part in parts:
            if isinstance(part, dict) and "text" in part:
                reply_text += part["text"]
            elif (
                isinstance(part, dict)
                and isinstance(part.get("root"), dict)
                and "text" in part["root"]
            ):
                reply_text += part["root"]["text"]

        return {"reply": reply_text}

    def _check_completed_result_workspace(self, task_id: str, result_dict: dict[str, Any]) -> None:
        """Refuse a completed implementer/rebase result that disagrees with the workspace (#949).

        Generic for any target repository. Skips a workspace that is not a git
        checkout, and a result without SHAs (non-completed or another role).
        """

        if result_dict.get("outcome") != "completed":
            return
        try:
            ImplementerResult.model_validate(result_dict)
        except ValueError:
            try:
                RebaseResult.model_validate(result_dict)
            except ValueError:
                # Not a valid completed ImplementerResult/RebaseResult: the hub
                # owns schema refusal; do not preempt its message.
                return
        head_sha = result_dict.get("head_sha")
        if not isinstance(head_sha, str) or not SHA_HEX_40_RE.fullmatch(head_sha):
            return
        commits = result_dict.get("commits")
        commit_entries = commits if isinstance(commits, list) else []

        workspace = (
            self.workspace_path or self.settings.workspace or self.settings.cwd or Path.cwd()
        )
        git_env = _git_environment(self.settings.environ)

        def git(*args: str) -> tuple[bool, str]:
            code, out, error = _git_probe(workspace, *args, env=git_env)
            if code is None:
                raise ValueError(
                    f"could not inspect the workspace with `git {' '.join(args)}`: {error}; "
                    "check the repository and retry"
                )
            return code == 0, out

        code, inside, detail = _git_probe(
            workspace, "rev-parse", "--is-inside-work-tree", env=git_env
        )
        if code is None:
            raise ValueError(
                "could not inspect the workspace with `git rev-parse --is-inside-work-tree`: "
                f"{detail}; check the repository and retry"
            )
        if code != 0:
            has_metadata = _workspace_has_git_metadata(workspace, env=git_env)
            if "not a git repository" in detail.lower() and not has_metadata:
                return
            hint = (
                " Git metadata is present; check the repository and retry."
                if has_metadata
                else " Check the repository and retry."
            )
            raise ValueError(
                "could not inspect the workspace with `git rev-parse --is-inside-work-tree`: "
                f"{detail or f'exit {code}'};{hint}"
            )
        if inside != "true":
            return

        head = head_sha.lower()
        ok, _ = git("cat-file", "-e", f"{head}^{{commit}}")
        if not ok:
            raise ValueError(
                f"head_sha {head_sha} is not a commit in this workspace "
                f"(git cat-file -e {head_sha}^{{commit}} failed); push your commits and "
                "report the full 40-character SHA from `git rev-parse HEAD`"
            )
        for index, commit in enumerate(commit_entries):
            if not isinstance(commit, str):
                continue
            commit_sha = commit.lower()
            ok, _ = git("cat-file", "-e", f"{commit_sha}^{{commit}}")
            if not ok:
                raise ValueError(
                    f"commits[{index}] {commit} is not a commit in this workspace "
                    f"(git cat-file -e {commit}^{{commit}} failed); list only full commit SHAs "
                    "from the pushed branch history"
                )
            ok, _ = git("merge-base", "--is-ancestor", commit_sha, head)
            if not ok:
                raise ValueError(
                    f"commits[{index}] {commit} is not an ancestor of head_sha {head_sha}; "
                    "list only commits in the pushed branch history ending at head_sha"
                )

        ok, actual_head = git("rev-parse", "HEAD")
        if not ok or actual_head.lower() != head:
            actual = actual_head if ok and actual_head else "no commit"
            raise ValueError(
                f"head_sha {head_sha} is not git rev-parse HEAD ({actual}); commit and push "
                "the work, then report the full SHA from `git rev-parse HEAD`"
            )

        branch = self._task_branches.get(task_id)
        if branch:
            ref = f"refs/remotes/origin/{branch}"
            ok, remote = git("rev-parse", "--verify", ref)
            if not ok or remote.lower() != head:
                detail = f"{ref} is {remote}" if ok else f"{ref} does not exist"
                raise ValueError(
                    f"head_sha {head_sha} is not the pushed head of `{branch}` ({detail}); "
                    f"push with `git push origin {branch}`, then report `git rev-parse HEAD`"
                )

        ok, status = git("status", "--porcelain", "--untracked-files=no")
        if not ok:
            raise ValueError(
                "could not check the workspace with `git status --porcelain "
                "--untracked-files=no`; check the repository and retry"
            )
        if status:
            raise ValueError(
                "the workspace has uncommitted changes to tracked files "
                "(`git status --porcelain --untracked-files=no` is not empty); commit and "
                "push them, then report `git rev-parse HEAD`"
            )

    async def submit_result(
        self,
        task_id: str,
        result: TaskResult | dict[str, Any] | str,
        summary: str | None = None,
        artifacts: list[Any] | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Report final typed result (or status/summary) for a task."""
        if not self.context_id:
            raise RuntimeError("Worker has not joined yet; call join first")

        self._pending_questions.pop(task_id, None)

        if isinstance(result, (ImplementerResult, ReviewerResult, RebaseResult, CloseoutResult)):
            result_dict = result.model_dump(mode="json")
            summary_text = result.summary
        elif isinstance(result, dict):
            result_dict = result
            summary_text = str(result.get("summary", ""))
        elif isinstance(result, str):
            clean_status = result.strip().lower()
            if clean_status not in ("completed", "failed"):
                raise ValueError(
                    "status must be 'completed' or 'failed'; use the typed result object from "
                    "your assigned role guide"
                )
            summary_text = summary or ""
            result_dict = {
                "outcome": clean_status,
                "summary": summary_text,
            }
            if artifacts:
                for art in artifacts:
                    if isinstance(art, dict) and "url" in art:
                        result_dict["pr_url"] = art["url"]
        else:
            raise TypeError(
                "result must be ImplementerResult, ReviewerResult, RebaseResult, "
                "CloseoutResult, dict, or str, "
                f"got {type(result)}"
            )

        self._check_completed_result_workspace(task_id, result_dict)

        outcome = result_dict.get("outcome")
        verdict = result_dict.get("verdict")
        if outcome == "completed" or verdict in ("approved", "changes_requested"):
            terminal_status = "completed"
        elif outcome in ("blocked", "failed") or verdict == "failed":
            terminal_status = "failed"
        else:
            terminal_status = (
                "completed" if isinstance(result, str) and result == "completed" else "failed"
            )

        if operation_id is not None:
            op_id = operation_id
        else:
            pending = self._pending_results.get(task_id)
            if pending is not None and pending[0] == result_dict:
                op_id = pending[1]
            else:
                op_id = uuid4().hex
                self._pending_results[task_id] = (result_dict, op_id)

        metadata: dict[str, Any] = {
            MetaKeys.KIND: "result",
            MetaKeys.STATUS: terminal_status,
            MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
            MetaKeys.OPERATION_ID: op_id,
            MetaKeys.RESULT: result_dict,
            MetaKeys.ARTIFACTS: artifacts or [],
            MetaKeys.WORKER_INSTANCE_ID: self.worker_instance_id,
        }

        params = {
            "message": {
                "messageId": uuid4().hex,
                "taskId": task_id,
                "contextId": self.context_id,
                "role": "user",
                "parts": [{"kind": "text", "text": summary_text}],
                "metadata": metadata,
            }
        }
        await self._post_rpc("message/send", params)
        self._pending_progress.pop(task_id, None)
        self.current_task_id = None
        return {
            "status": terminal_status,
            "task_id": task_id,
            "summary": summary_text,
            "result": result_dict,
        }
