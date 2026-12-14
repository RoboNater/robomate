#!/usr/bin/env python3
"""Read-only pretty-printer and live follower for robomate agent logs (#772).

Reads a run's `<run_dir>/logs/<agent>.log` (or a Claude Code session transcript)
and renders one short, sanitized line per event:

    python3 scripts/view-agent-log.py /path/to/run/logs/bob.log
    python3 scripts/view-agent-log.py --run-dir /path/to/run bob --follow
    python3 scripts/view-agent-log.py --run-dir /path/to/run bob --tail 40 --hide-waits
    python3 scripts/view-agent-log.py --run-dir /path/to/run bob --transcript

This tool shows untrusted agent and tool payloads for a local operator; terminal
control sequences are stripped and remaining control characters are escaped.
Nothing it prints should feed agent context.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

ROOT = Path(__file__).resolve().parents[1]
_COMMON_SRC = ROOT / "packages" / "common" / "src"
if str(_COMMON_SRC) not in sys.path:
    sys.path.insert(0, str(_COMMON_SRC))

from agent_hub_common.stdio import (  # noqa: E402
    escape_unencodable_output,
    strip_terminal_sequences,
)

DEFAULT_MAX_CHARS = 300
DEFAULT_POLL_INTERVAL_S = 0.2
DEFAULT_IDLE_FLUSH_S = 0.5
SUPPORTED_HARNESSES = ("claude-code", "codex", "opencode", "antigravity", "devin")
HUB_WAIT_TOOLS = frozenset({"await_assignment", "wait_for_event"})

_LAUNCHER_PREFIX = "agent-launcher: "
_LAUNCH_ACTION_RE = re.compile(r"^agent-launcher:\s+(start|resume)\s+\(([a-z0-9-]+)\)\s+(.*)$")
_LAUNCHER_PID_RE = re.compile(r";\s*launcher pid\s+\d+\s*$")
_LAUNCHER_CONVERSATION_RE = re.compile(r"\bconversation\s+([A-Za-z0-9_.-]+)")
_SAFE_CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_LAUNCHER_SUPERVISOR_PREFIXES = (
    "agent-launcher: supervising workflow ",
    "agent-launcher: workflow ",
    "agent-launcher: interrupted; ",
    "agent-launcher: earlier log of another harness ",
)
_LAUNCHER_RELEASED_RE = re.compile(r"^agent-launcher:\s+\S+\s+was released by the hub\b")

_CODEX_HEADER_RE = re.compile(r"^OpenAI Codex v\S+")
_CODEX_MCP_RE = re.compile(r"^mcp:\s+(\S+)\s+(started|\(completed\)|\(failed\))(.*)$")
_CODEX_EXEC_RESULT_RE = re.compile(r"^ (?:succeeded in (\S+):|exited (-?\d+) in (\S+):)$")
_CODEX_TOKENS_COUNT_RE = re.compile(r"^[\d,]+$")
#: ``codex exec --json`` thread events (#790). ``error`` is handled within a
#: Codex JSON log but is not used for detection: OpenCode also emits one.
_CODEX_JSON_EVENT_TYPES = frozenset(
    {
        "thread.started",
        "turn.started",
        "turn.completed",
        "turn.failed",
        "item.started",
        "item.updated",
        "item.completed",
        "error",
    }
)
_CODEX_JSON_DETECT_TYPES = frozenset(
    {
        "thread.started",
        "turn.started",
        "turn.completed",
        "turn.failed",
        "item.started",
        "item.updated",
        "item.completed",
    }
)

_CLAUDE_QUIET_SYSTEM_SUBTYPES = frozenset(
    {
        "init",
        "thinking_tokens",
        "permission_check_status",
        "task_started",
        "task_notification",
        "permission_denied",
        "code_change_published",
        "hook_started",
        "hook_progress",
        "hook_response",
        "compact_boundary",
        "status",
    }
)
_CLAUDE_QUIET_TYPES = frozenset(
    {
        "rate_limit_event",
        "file-history-snapshot",
        "queue-operation",
    }
)
_CLAUDE_DETECT_TYPES = frozenset(
    {
        "system",
        "assistant",
        "user",
        "result",
        "tool_progress",
        "rate_limit_event",
        "file-history-snapshot",
        "queue-operation",
    }
)
_OPENCODE_DETECT_TYPES = frozenset({"step_start", "step_finish", "text", "tool_use"})
_ANTIGRAVITY_DETECT_EVENTS = frozenset({"init", "step_update", "result"})


@dataclass(frozen=True)
class Entry:
    """Common rendered event across all harness parsers."""

    kind: str
    text: str = ""
    timestamp: str | None = None
    tool: str | None = None
    is_wait: bool = False


def sanitize_single_line(text: str) -> str:
    """Strip ANSI/VT sequences, flatten newlines/tabs, and escape remaining controls."""
    cleaned = strip_terminal_sequences(text)
    cleaned = re.sub(r"[ \t]*[\r\n]+[ \t]*", " ", cleaned)
    cleaned = cleaned.replace("\t", " ")
    return cleaned.strip()


def truncate_text(text: str, max_chars: int | None) -> str:
    """Truncate ``text`` to ``max_chars`` with an ellipsis when enabled."""
    if max_chars is None or max_chars <= 0 or len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3] + "..."


def format_entry(
    entry: Entry,
    *,
    full: bool = False,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Render one common ``Entry`` as a single terminal-safe line."""
    limit = None if full else max_chars
    ts = sanitize_single_line(entry.timestamp) if entry.timestamp else ""
    kind = sanitize_single_line(entry.kind)
    tool = sanitize_single_line(entry.tool) if entry.tool else ""
    body = truncate_text(sanitize_single_line(entry.text), limit)

    prefix = f"{ts} " if ts else ""
    if kind in ("CALL", "PROG"):
        parts = [kind]
        if tool:
            parts.append(tool)
        if body:
            parts.append(body)
        return prefix + " ".join(parts)
    if kind in ("ok", "ERR"):
        parts = [kind]
        if tool:
            parts.append(f"[{tool}]")
        if body:
            parts.append(body)
        return prefix + " ".join(parts)
    if body:
        return f"{prefix}{kind} {body}"
    return f"{prefix}{kind}"


def is_hub_wait_tool(tool_name: str, tool_input: Any = None) -> bool:
    """Return True if ``tool_name`` (or AntiGravity MCP payload) is a hub wait tool."""
    normalized = tool_name.strip().lower()
    if normalized in HUB_WAIT_TOOLS:
        return True
    for wait_tool in HUB_WAIT_TOOLS:
        if normalized.endswith(
            (f"__{wait_tool}", f"_{wait_tool}", f"/{wait_tool}", f":{wait_tool}", f".{wait_tool}")
        ):
            return True
    if isinstance(tool_input, dict):
        for key in ("ToolName", "tool_name"):
            inner = tool_input.get(key)
            if isinstance(inner, str) and inner.strip().lower() in HUB_WAIT_TOOLS:
                return True
    return False


def iso_to_hms(value: Any) -> str | None:
    """Parse an ISO-8601 timestamp into UTC ``HH:MM:SS``, or None if absent/invalid."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if moment.tzinfo is not None:
            moment = moment.astimezone(UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return moment.strftime("%H:%M:%S")


def ms_to_hms(value: Any) -> str | None:
    """Convert epoch milliseconds into UTC ``HH:MM:SS``, or None if absent/invalid."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        seconds = float(value) / 1000.0
        if not math.isfinite(seconds) or seconds <= 0:
            return None
        moment = datetime.fromtimestamp(seconds, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None
    return moment.strftime("%H:%M:%S")


def format_tool_input(value: Any) -> str:
    """Render tool call arguments compactly for display."""
    if value is None or value == {} or value == "":
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))
    except (TypeError, ValueError):
        return str(value)


def format_result_value(value: Any) -> str:
    """Render a tool result payload into readable text."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))
    except (TypeError, ValueError):
        return str(value)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _try_parse_json(line: str) -> tuple[bool, Any]:
    stripped = line.strip()
    if not stripped or stripped[0] not in "{[":
        return False, None
    try:
        return True, json.loads(stripped)
    except ValueError:
        return False, None


class HarnessParser:
    """Base interface for per-harness streaming line parsers."""

    name: str = "unknown"

    @property
    def in_exec_output(self) -> bool:
        return False

    def feed(self, line: str) -> list[Entry]:
        if not line.strip():
            return []
        return [Entry(kind="RAW", text=line)]

    def feed_split(self, line: str) -> tuple[list[Entry], list[Entry]]:
        """Feed ``line``, separating flushed prior-block entries from new entries."""
        return [], self.feed(line)

    @property
    def has_idle_pending(self) -> bool:
        """True when a buffered event is waiting for an idle-settle flush."""
        return False

    def flush(self) -> list[Entry]:
        return []

    def flush_idle(self) -> list[Entry]:
        """Flush buffered events that are complete at a quiet --follow EOF."""
        return []


class ClaudeCodeParser(HarnessParser):
    """Parser for Claude Code ``--output-format stream-json`` and session transcripts."""

    name = "claude-code"

    def __init__(self) -> None:
        self._tool_names: dict[str, str] = {}
        self._wait_ids: set[str] = set()
        self._seen_progress: set[str] = set()
        self._last_assistant_text: str | None = None

    def _result_content_text(self, content: Any) -> str:
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            all_tool_refs = bool(content)
            for item in content:
                if isinstance(item, dict):
                    item_type = item.get("type")
                    if item_type == "tool_reference" and isinstance(item.get("tool_name"), str):
                        parts.append(item["tool_name"])
                        continue
                    all_tool_refs = False
                    if item_type == "text" and isinstance(item.get("text"), str):
                        parts.append(item["text"])
                    else:
                        parts.append(format_result_value(item))
                else:
                    all_tool_refs = False
                    parts.append(str(item))
            return (", " if all_tool_refs else " ").join(part for part in parts if part)
        return format_result_value(content)

    def feed(self, line: str) -> list[Entry]:
        if not line.strip():
            return []
        parsed, obj = _try_parse_json(line)
        if not parsed or not isinstance(obj, dict):
            return [Entry(kind="RAW", text=line)]

        record_type = obj.get("type")
        ts = iso_to_hms(obj.get("timestamp"))
        if not isinstance(record_type, str):
            return [Entry(kind="RAW", text=line, timestamp=ts)]

        if record_type in _CLAUDE_QUIET_TYPES:
            return []

        if record_type == "system":
            subtype = obj.get("subtype")
            if isinstance(subtype, str) and subtype in _CLAUDE_QUIET_SYSTEM_SUBTYPES:
                return []
            return [Entry(kind="RAW", text=line, timestamp=ts)]

        if record_type == "tool_progress":
            parent_id = obj.get("parent_tool_use_id")
            raw_id = obj.get("tool_use_id")
            real_id = parent_id if isinstance(parent_id, str) and parent_id else raw_id
            tool_name_raw = obj.get("tool_name")
            tool_name = (
                tool_name_raw
                if isinstance(tool_name_raw, str) and tool_name_raw
                else (self._tool_names.get(real_id, "") if isinstance(real_id, str) else "")
            )
            is_wait = is_hub_wait_tool(tool_name) or (
                isinstance(real_id, str) and real_id in self._wait_ids
            )
            if isinstance(real_id, str) and real_id:
                if real_id in self._seen_progress:
                    return []
                self._seen_progress.add(real_id)
            elapsed = obj.get("elapsed_time_seconds")
            detail = f"running ({elapsed}s)" if elapsed is not None else "running"
            return [
                Entry(
                    kind="PROG",
                    tool=tool_name or None,
                    text=detail,
                    timestamp=ts,
                    is_wait=is_wait,
                )
            ]

        if record_type == "assistant":
            message = obj.get("message")
            if not isinstance(message, dict):
                return [Entry(kind="RAW", text=line, timestamp=ts)]
            content = message.get("content")
            if isinstance(content, str):
                if not content.strip():
                    return []
                self._last_assistant_text = content.strip()
                return [Entry(kind="TEXT", text=content, timestamp=ts)]
            if not isinstance(content, list):
                return [Entry(kind="RAW", text=line, timestamp=ts)]
            entries: list[Entry] = []
            for block in content:
                if not isinstance(block, dict):
                    entries.append(Entry(kind="RAW", text=str(block), timestamp=ts))
                    continue
                btype = block.get("type")
                if not isinstance(btype, str):
                    entries.append(Entry(kind="RAW", text=format_result_value(block), timestamp=ts))
                    continue
                if btype in ("thinking", "redacted_thinking"):
                    continue
                if btype == "text":
                    text = block.get("text")
                    if isinstance(text, str) and text.strip():
                        self._last_assistant_text = text.strip()
                        entries.append(Entry(kind="TEXT", text=text, timestamp=ts))
                elif btype == "tool_use":
                    call_id = block.get("id")
                    raw_name = block.get("name")
                    name = raw_name if isinstance(raw_name, str) and raw_name else "unknown"
                    tool_input = block.get("input")
                    is_wait = is_hub_wait_tool(name, tool_input)
                    if isinstance(call_id, str) and call_id:
                        self._tool_names[call_id] = name
                        if is_wait:
                            self._wait_ids.add(call_id)
                    entries.append(
                        Entry(
                            kind="CALL",
                            tool=name,
                            text=format_tool_input(tool_input),
                            timestamp=ts,
                            is_wait=is_wait,
                        )
                    )
                else:
                    entries.append(Entry(kind="RAW", text=format_result_value(block), timestamp=ts))
            return entries

        if record_type == "user":
            message = obj.get("message")
            if not isinstance(message, dict):
                return [Entry(kind="RAW", text=line, timestamp=ts)]
            content = message.get("content")
            if isinstance(content, str):
                if not content.strip():
                    return []
                return [Entry(kind="MSG", text=content, timestamp=ts)]
            if not isinstance(content, list):
                return [Entry(kind="RAW", text=line, timestamp=ts)]
            entries = []
            for block in content:
                if not isinstance(block, dict):
                    entries.append(Entry(kind="RAW", text=str(block), timestamp=ts))
                    continue
                btype = block.get("type")
                if btype == "tool_result":
                    call_id = block.get("tool_use_id")
                    result_tool = (
                        self._tool_names.get(call_id) if isinstance(call_id, str) else None
                    )
                    is_wait = (isinstance(call_id, str) and call_id in self._wait_ids) or (
                        result_tool is not None and is_hub_wait_tool(result_tool)
                    )
                    if isinstance(call_id, str):
                        self._seen_progress.discard(call_id)
                    is_error = bool(block.get("is_error", False))
                    body = self._result_content_text(block.get("content"))
                    entries.append(
                        Entry(
                            kind="ERR" if is_error else "ok",
                            tool=result_tool,
                            text=body,
                            timestamp=ts,
                            is_wait=is_wait,
                        )
                    )
                elif btype == "text":
                    text = block.get("text")
                    if isinstance(text, str) and text.strip():
                        entries.append(Entry(kind="MSG", text=text, timestamp=ts))
                else:
                    entries.append(Entry(kind="RAW", text=format_result_value(block), timestamp=ts))
            return entries

        if record_type == "result":
            is_error = bool(obj.get("is_error", False))
            res_text = obj.get("result")
            if is_error:
                detail = format_result_value(res_text or obj.get("subtype") or "error")
                return [Entry(kind="ERR", text=detail, timestamp=ts)]
            if isinstance(res_text, str) and res_text.strip():
                if res_text.strip() == self._last_assistant_text:
                    return []
                self._last_assistant_text = res_text.strip()
                return [Entry(kind="TEXT", text=res_text, timestamp=ts)]
            return []

        return [Entry(kind="RAW", text=line, timestamp=ts)]


class OpenCodeParser(HarnessParser):
    """Parser for OpenCode JSONL logs."""

    name = "opencode"

    def feed(self, line: str) -> list[Entry]:
        if not line.strip():
            return []
        parsed, obj = _try_parse_json(line)
        if not parsed or not isinstance(obj, dict):
            return [Entry(kind="RAW", text=line)]

        record_type = obj.get("type")
        top_ts = ms_to_hms(obj.get("timestamp"))
        if not isinstance(record_type, str):
            return [Entry(kind="RAW", text=line, timestamp=top_ts)]

        if record_type in ("step_start", "step_finish"):
            return []

        if record_type == "text":
            part = obj.get("part")
            if not isinstance(part, dict) or not isinstance(part.get("text"), str):
                return [Entry(kind="RAW", text=line, timestamp=top_ts)]
            text = part["text"]
            if not text.strip():
                return []
            timing = _as_dict(part.get("time"))
            ts = top_ts or ms_to_hms(timing.get("end")) or ms_to_hms(timing.get("start"))
            return [Entry(kind="TEXT", text=text, timestamp=ts)]

        if record_type == "tool_use":
            part = obj.get("part")
            if not isinstance(part, dict):
                return [Entry(kind="RAW", text=line, timestamp=top_ts)]
            raw_tool = part.get("tool")
            tool_name = raw_tool if isinstance(raw_tool, str) and raw_tool else "unknown"
            state = _as_dict(part.get("state"))
            timing = _as_dict(state.get("time"))
            call_ts = ms_to_hms(timing.get("start")) or top_ts
            result_ts = ms_to_hms(timing.get("end")) or top_ts
            tool_input = state.get("input")
            is_wait = is_hub_wait_tool(tool_name, tool_input)

            entries = [
                Entry(
                    kind="CALL",
                    tool=tool_name,
                    text=format_tool_input(tool_input),
                    timestamp=call_ts,
                    is_wait=is_wait,
                )
            ]

            raw_status = state.get("status")
            status = raw_status if isinstance(raw_status, str) else None
            exit_code = self._extract_exit_code(state)
            is_error = (status == "error") or (exit_code is not None and exit_code != 0)
            if is_error:
                raw_err = (
                    state.get("error")
                    if status == "error" and state.get("error") is not None
                    else state.get("output")
                )
                body = format_result_value(raw_err)
                if exit_code is not None and exit_code != 0:
                    lowered = body.lower()
                    has_exit = (
                        f"exit {exit_code}" in lowered or f"exit code: {exit_code}" in lowered
                    )
                    if not has_exit:
                        body = f"exit {exit_code}: {body}" if body else f"exit {exit_code}"
                entries.append(
                    Entry(
                        kind="ERR",
                        tool=tool_name,
                        text=body,
                        timestamp=result_ts,
                        is_wait=is_wait,
                    )
                )
            elif status in ("completed", "done", "success") or "output" in state:
                entries.append(
                    Entry(
                        kind="ok",
                        tool=tool_name,
                        text=format_result_value(state.get("output")),
                        timestamp=result_ts,
                        is_wait=is_wait,
                    )
                )
            return entries

        return [Entry(kind="RAW", text=line, timestamp=top_ts)]

    @staticmethod
    def _extract_exit_code(state: dict[str, Any]) -> int | None:
        meta = state.get("metadata")
        if not isinstance(meta, dict):
            return None
        inner = meta.get("metadata")
        if isinstance(inner, dict):
            candidate = inner.get("exit")
            if isinstance(candidate, int) and not isinstance(candidate, bool):
                return candidate
        candidate = meta.get("exit")
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            return candidate
        return None


class AntiGravityParser(HarnessParser):
    """Parser for AntiGravity JSONL logs (``event`` discriminator)."""

    name = "antigravity"

    def __init__(self) -> None:
        self._emitted_tool_steps: set[int] = set()
        self._text_buffers: dict[int, list[str]] = {}
        self._last_response_text: str | None = None

    def _flush_text_buffers(self) -> list[Entry]:
        entries: list[Entry] = []
        for step_index in list(self._text_buffers):
            joined = "".join(self._text_buffers.pop(step_index))
            if joined.strip():
                self._last_response_text = joined.strip()
                entries.append(Entry(kind="TEXT", text=joined))
        return entries

    def feed(self, line: str) -> list[Entry]:
        if not line.strip():
            return []
        parsed, obj = _try_parse_json(line)
        if not parsed or not isinstance(obj, dict):
            return [Entry(kind="RAW", text=line)]

        event = obj.get("event")
        if not isinstance(event, str):
            return [Entry(kind="RAW", text=line)]
        if event == "init":
            return []

        if event == "step_update":
            step = obj.get("step_update")
            if not isinstance(step, dict):
                return [Entry(kind="RAW", text=line)]
            step_type = step.get("step_type")
            if not isinstance(step_type, str):
                return [Entry(kind="RAW", text=line)]
            raw_state = step.get("state")
            state = raw_state if isinstance(raw_state, str) else ""
            raw_index = step.get("step_index")
            step_index = (
                raw_index
                if isinstance(raw_index, int) and not isinstance(raw_index, bool)
                else None
            )
            idx_key = step_index if step_index is not None else -1

            if step_type == "tool":
                tool_info = _as_dict(step.get("tool_info"))
                raw_name = step.get("tool_name") or tool_info.get("name")
                tool_name = raw_name if isinstance(raw_name, str) and raw_name else "unknown"
                params = tool_info.get("parameters")
                is_wait = is_hub_wait_tool(tool_name, params)
                entries: list[Entry] = []

                unseen_call = step_index is None or step_index not in self._emitted_tool_steps
                if state == "ACTIVE":
                    if unseen_call:
                        if step_index is not None:
                            self._emitted_tool_steps.add(step_index)
                        entries.append(
                            Entry(
                                kind="CALL",
                                tool=tool_name,
                                text=format_tool_input(params),
                                is_wait=is_wait,
                            )
                        )
                    return entries

                if state in ("DONE", "ERROR", "FAILED", "CANCELLED"):
                    if unseen_call:
                        if step_index is not None:
                            self._emitted_tool_steps.add(step_index)
                        entries.append(
                            Entry(
                                kind="CALL",
                                tool=tool_name,
                                text=format_tool_input(params),
                                is_wait=is_wait,
                            )
                        )
                    err_val = tool_info.get("error") or step.get("error")
                    is_error = (
                        state in ("ERROR", "FAILED", "CANCELLED")
                        or bool(tool_info.get("is_error"))
                        or bool(err_val)
                    )
                    body = format_result_value(
                        err_val if is_error and err_val else tool_info.get("output")
                    )
                    entries.append(
                        Entry(
                            kind="ERR" if is_error else "ok",
                            tool=tool_name,
                            text=body,
                            is_wait=is_wait,
                        )
                    )
                    return entries

                return [Entry(kind="RAW", text=line)]

            if step_type == "agent_response":
                delta = step.get("text_delta")
                if isinstance(delta, str):
                    self._text_buffers.setdefault(idx_key, []).append(delta)
                elif isinstance(step.get("text"), str) and idx_key not in self._text_buffers:
                    self._text_buffers.setdefault(idx_key, []).append(step["text"])
                if state in ("DONE", "ERROR", "FAILED", "CANCELLED"):
                    joined = "".join(self._text_buffers.pop(idx_key, []))
                    if joined.strip():
                        self._last_response_text = joined.strip()
                        return [Entry(kind="TEXT", text=joined)]
                return []

            if step_type in ("user_input", "system_message"):
                text = step.get("text")
                if step_type == "user_input" and isinstance(text, str) and text.strip():
                    return [Entry(kind="MSG", text=text)]
                return []

            return [Entry(kind="RAW", text=line)]

        if event == "result":
            entries = self._flush_text_buffers()
            res = _as_dict(obj.get("result"))
            raw_status = res.get("status")
            status = raw_status if isinstance(raw_status, str) else ""
            response = res.get("response")
            if status.upper() not in ("", "SUCCESS", "OK"):
                err_text = format_result_value(res.get("error") or response or status)
                entries.append(Entry(kind="ERR", text=err_text))
            elif (
                isinstance(response, str)
                and response.strip()
                and (
                    self._last_response_text is None or response.strip() != self._last_response_text
                )
            ):
                self._last_response_text = response.strip()
                entries.append(Entry(kind="TEXT", text=response))
            return entries

        return [Entry(kind="RAW", text=line)]

    def flush(self) -> list[Entry]:
        return self._flush_text_buffers()


def _short_codex_command(command_line: str) -> str:
    """Compact command label for a sole open Codex exec result."""
    text = sanitize_single_line(command_line)
    in_idx = text.rfind(" in ")
    if in_idx > 0:
        text = text[:in_idx].strip()
    return truncate_text(text, 60)


class CodexTextParser(HarnessParser):
    """Best-effort parser for plain-text Codex CLI logs.

    Codex results carry no call ID and can arrive out of order, so a result only
    names a command when a single ``exec`` call is open.
    """

    name = "codex-text"

    def __init__(self) -> None:
        self._state = "idle"
        self._at_launch_start = True
        self._header_dashes = 0
        self._header_banner: str | None = None
        self._buffer: list[str] = []
        self._open_exec_count = 0
        self._sole_open_exec: str | None = None
        self._parallel_unsettled = False
        self._exec_res_is_error = False
        self._exec_res_meta = ""
        self._exec_res_tool: str | None = None
        self._exec_res_lines: list[str] = []
        self._last_line_was_blank = False
        self._last_codex_text: str | None = None
        self._tokens_raw: list[str] = []
        self._patch_status: str | None = None
        self._patch_target: str | None = None
        self._patch_confirmed = False
        self._patch_extra_lines: list[str] = []
        self._flushed_on_feed = 0

    @property
    def in_exec_output(self) -> bool:
        return self._state in ("exec_output", "exec_output_settled")

    @property
    def has_idle_pending(self) -> bool:
        if self._state == "exec_output":
            return bool(self._exec_res_lines) or self._last_line_was_blank
        if self._state in ("codex", "user", "after_tokens"):
            return bool(self._buffer)
        return False

    @staticmethod
    def _is_top_level_header(line: str, *, allow_banner: bool = False) -> bool:
        return (
            line in ("user", "codex", "exec", "apply patch", "tokens used")
            or (allow_banner and bool(_CODEX_HEADER_RE.match(line)))
            or bool(_CODEX_MCP_RE.match(line))
        )

    @staticmethod
    def _is_exec_exit_header(line: str) -> bool:
        """Top-level headers allowed to end ``exec_output`` after a blank line.

        Excludes ``tokens used`` and the ``OpenAI Codex v...`` startup banner so
        command output containing those lines after a blank line is preserved
        verbatim rather than dropped or consumed by metadata/header states.
        """
        return line in ("user", "codex", "exec", "apply patch") or bool(_CODEX_MCP_RE.match(line))

    def _flush_state(self) -> list[Entry]:
        entries = self._flush_state_inner()
        self._flushed_on_feed += len(entries)
        return entries

    def _flush_state_inner(self) -> list[Entry]:
        state = self._state
        self._state = "idle"
        self._last_line_was_blank = False

        if state == "header":
            banner = self._header_banner
            dashes = self._header_dashes
            self._header_banner = None
            self._header_dashes = 0
            if dashes == 0 and banner:
                return [Entry(kind="RAW", text=banner)]
            return []

        if state == "exec_cmd":
            return [Entry(kind="RAW", text="exec")]

        if state == "user":
            text = "\n".join(self._buffer).strip()
            self._buffer = []
            return [Entry(kind="MSG", text=text)] if text else []

        if state == "codex":
            text = "\n".join(self._buffer).strip()
            self._buffer = []
            if not text:
                return []
            self._last_codex_text = sanitize_single_line(text)
            return [Entry(kind="TEXT", text=text)]

        if state == "tokens_count":
            raw_lines = self._tokens_raw
            self._tokens_raw = []
            return [Entry(kind="RAW", text=item) for item in raw_lines if item.strip()]

        if state == "after_tokens":
            text = "\n".join(self._buffer).strip()
            raw_lines = self._tokens_raw
            self._buffer = []
            self._tokens_raw = []
            if not text:
                if self._last_codex_text is not None:
                    return []
                return [Entry(kind="RAW", text=item) for item in raw_lines if item.strip()]
            if self._last_codex_text and sanitize_single_line(text) == self._last_codex_text:
                return []
            entries: list[Entry] = []
            if self._last_codex_text is None:
                entries.extend(Entry(kind="RAW", text=item) for item in raw_lines if item.strip())
            self._last_codex_text = sanitize_single_line(text)
            entries.append(Entry(kind="TEXT", text=text))
            return entries

        if state == "exec_output":
            body = "\n".join(self._exec_res_lines).strip()
            self._exec_res_lines = []
            detail = f"{self._exec_res_meta} {body}".strip() if self._exec_res_meta else body
            entry = Entry(
                kind="ERR" if self._exec_res_is_error else "ok",
                tool=self._exec_res_tool,
                text=detail,
            )
            self._exec_res_meta = ""
            self._exec_res_tool = None
            return [entry]

        if state == "apply_patch":
            status = self._patch_status or ""
            target = self._patch_target or ""
            confirmed = self._patch_confirmed
            extra_lines = self._patch_extra_lines
            self._patch_status = None
            self._patch_target = None
            self._patch_confirmed = False
            self._patch_extra_lines = []
            if not confirmed:
                return [Entry(kind="RAW", text="apply patch")]
            entries = [Entry(kind="CALL", tool="apply_patch", text=target)]
            extra_text = "\n".join(extra_lines).strip()
            if status:
                is_err = "fail" in status.lower() or "error" in status.lower()
                detail = f"{status} {extra_text}".strip() if extra_text else status
                entries.append(
                    Entry(
                        kind="ERR" if is_err else "ok",
                        tool="apply_patch",
                        text=detail,
                    )
                )
            elif extra_text:
                entries.append(Entry(kind="RAW", text=extra_text))
            return entries

        self._buffer = []
        self._tokens_raw = []
        self._exec_res_meta = ""
        self._exec_res_tool = None
        return []

    def _start_exec_result(self, match: re.Match[str]) -> list[Entry]:
        entries = self._flush_state()
        self._at_launch_start = False
        succeeded_dur, exit_code, exited_dur = match.groups()
        if (
            not self._parallel_unsettled
            and self._open_exec_count == 1
            and self._sole_open_exec is not None
        ):
            tool_label: str | None = f"exec: {self._sole_open_exec}"
        else:
            tool_label = None
        self._open_exec_count = max(0, self._open_exec_count - 1)
        self._sole_open_exec = None

        if succeeded_dur is not None:
            self._exec_res_is_error = False
            self._exec_res_meta = f"({succeeded_dur})"
        else:
            self._exec_res_is_error = exit_code != "0"
            self._exec_res_meta = f"(exit {exit_code}, {exited_dur})"
        self._exec_res_tool = tool_label
        self._exec_res_lines = []
        self._state = "exec_output"
        self._last_line_was_blank = False
        return entries

    def _dispatch_top_level(self, line: str) -> list[Entry]:
        if self._at_launch_start and _CODEX_HEADER_RE.match(line):
            entries = self._flush_state()
            self._state = "header"
            self._header_dashes = 0
            self._header_banner = line
            return entries

        if line == "user":
            entries = self._flush_state()
            self._at_launch_start = False
            self._state = "user"
            self._buffer = []
            return entries

        if line == "codex":
            entries = self._flush_state()
            self._at_launch_start = False
            self._state = "codex"
            self._buffer = []
            return entries

        if line == "exec":
            entries = self._flush_state()
            self._at_launch_start = False
            self._state = "exec_cmd"
            return entries

        if line == "apply patch":
            entries = self._flush_state()
            self._at_launch_start = False
            self._state = "apply_patch"
            self._patch_status = None
            self._patch_target = None
            self._patch_confirmed = False
            self._patch_extra_lines = []
            return entries

        if line == "tokens used":
            entries = self._flush_state()
            self._at_launch_start = False
            self._state = "tokens_count"
            self._tokens_raw = [line]
            return entries

        mcp_match = _CODEX_MCP_RE.match(line)
        if mcp_match:
            entries = self._flush_state()
            self._at_launch_start = False
            tool_name, action, rest = mcp_match.groups()
            is_wait = is_hub_wait_tool(tool_name)
            detail = rest.strip()
            if action == "started":
                entries.append(Entry(kind="CALL", tool=tool_name, text=detail, is_wait=is_wait))
            elif action == "(completed)":
                entries.append(
                    Entry(
                        kind="ok",
                        tool=tool_name,
                        text=detail or "completed",
                        is_wait=is_wait,
                    )
                )
            else:
                entries.append(
                    Entry(
                        kind="ERR",
                        tool=tool_name,
                        text=detail or "failed",
                        is_wait=is_wait,
                    )
                )
            return entries

        res_match = _CODEX_EXEC_RESULT_RE.match(line)
        if res_match:
            return self._start_exec_result(res_match)

        if not line.strip():
            return []

        return [Entry(kind="RAW", text=line)]

    def feed(self, line: str) -> list[Entry]:
        if self._state == "header":
            if line.strip() == "--------":
                self._header_dashes += 1
                if self._header_dashes >= 2:
                    self._state = "idle"
                    self._header_banner = None
                    self._at_launch_start = False
                return []
            if self._header_dashes == 0:
                entries = self._flush_state()
                self._at_launch_start = False
                entries.extend(self._dispatch_top_level(line))
                return entries
            return []

        if self._state == "exec_cmd":
            if not line.strip():
                return []
            if self._open_exec_count == 0 and not self._parallel_unsettled:
                self._sole_open_exec = _short_codex_command(line)
            else:
                self._sole_open_exec = None
                self._parallel_unsettled = True
            self._open_exec_count += 1
            self._state = "idle"
            return [Entry(kind="CALL", tool="exec", text=line)]

        if self._state == "exec_output":
            if not line.strip():
                self._last_line_was_blank = True
                return []
            res_match = _CODEX_EXEC_RESULT_RE.match(line)
            if res_match and (
                self._open_exec_count > 0
                or (self._last_line_was_blank and self._parallel_unsettled)
            ):
                return self._start_exec_result(res_match)
            if self._last_line_was_blank and self._is_exec_exit_header(line):
                return self._dispatch_top_level(line)
            self._last_line_was_blank = False
            self._exec_res_lines.append(line)
            return []

        if self._state == "exec_output_settled":
            if not line.strip():
                self._last_line_was_blank = True
                return []
            res_match = _CODEX_EXEC_RESULT_RE.match(line)
            if res_match and (
                self._open_exec_count > 0
                or (self._last_line_was_blank and self._parallel_unsettled)
            ):
                return self._start_exec_result(res_match)
            if self._is_exec_exit_header(line):
                return self._dispatch_top_level(line)
            self._state = "exec_output"
            self._last_line_was_blank = False
            self._exec_res_lines = [line]
            return []

        if self._state == "apply_patch":
            if not self._patch_confirmed:
                if line.startswith("patch:"):
                    self._patch_confirmed = True
                    self._patch_status = line.removeprefix("patch:").strip()
                    return []
                entries = self._flush_state()
                entries.extend(self._dispatch_top_level(line))
                return entries
            if line.startswith("patch:"):
                self._patch_status = line.removeprefix("patch:").strip()
                return []
            if self._is_top_level_header(line):
                return self._dispatch_top_level(line)
            res_match = _CODEX_EXEC_RESULT_RE.match(line)
            if res_match and (
                self._open_exec_count > 0
                or (self._last_line_was_blank and self._parallel_unsettled)
            ):
                return self._start_exec_result(res_match)
            if line.startswith("diff --git "):
                if self._patch_target is None:
                    self._patch_target = line.removeprefix("diff --git ").strip()
                self._patch_extra_lines.append(line)
                return []
            if not line.strip():
                self._last_line_was_blank = True
                return []
            self._last_line_was_blank = False
            if self._patch_target is None:
                self._patch_target = line.strip()
            else:
                self._patch_extra_lines.append(line)
            return []

        if self._state == "tokens_count":
            if not line.strip():
                return []
            if _CODEX_TOKENS_COUNT_RE.fullmatch(line.strip()):
                self._tokens_raw.append(line)
                self._state = "after_tokens"
                self._buffer = []
                return []
            entries = self._flush_state()
            entries.extend(self._dispatch_top_level(line))
            return entries

        if self._state in ("user", "codex", "after_tokens"):
            if self._is_top_level_header(line):
                return self._dispatch_top_level(line)
            res_match = _CODEX_EXEC_RESULT_RE.match(line)
            if res_match:
                return self._start_exec_result(res_match)
            self._buffer.append(line)
            return []

        return self._dispatch_top_level(line)

    def feed_split(self, line: str) -> tuple[list[Entry], list[Entry]]:
        self._flushed_on_feed = 0
        entries = self.feed(line)
        split = min(self._flushed_on_feed, len(entries))
        return entries[:split], entries[split:]

    def flush(self) -> list[Entry]:
        return self._flush_state()

    def flush_idle(self) -> list[Entry]:
        """Flush completed Codex blocks on quiet --follow EOF without splitting live results."""
        if self._state == "exec_output" and (self._exec_res_lines or self._last_line_was_blank):
            body = "\n".join(self._exec_res_lines).strip()
            self._exec_res_lines = []
            detail = f"{self._exec_res_meta} {body}".strip() if self._exec_res_meta else body
            entry = Entry(
                kind="ERR" if self._exec_res_is_error else "ok",
                tool=self._exec_res_tool,
                text=detail,
            )
            self._exec_res_meta = ""
            self._state = "exec_output_settled"
            return [entry]
        if self._state in ("codex", "user", "after_tokens") and self._buffer:
            return self._flush_state()
        return []


class CodexJsonParser(HarnessParser):
    """Parser for ``codex exec --json`` event lines (#790).

    Each thread item has a stable ``item.id``, so a completed call can be shown
    with the command or MCP tool it belongs to. Codex's events carry no
    timestamps, so none are invented. Diagnostics on stderr stay plain text and
    are routed through :class:`CodexTextParser` instead.
    """

    name = "codex-json"

    def __init__(self) -> None:
        self._started_items: set[str] = set()

    @staticmethod
    def _mcp_result_text(result: Any) -> str:
        """Render an MCP ``CallToolResult`` body, preferring its text content."""
        if not isinstance(result, dict):
            return format_result_value(result)
        content = result.get("content")
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                else:
                    parts.append(format_result_value(item))
            joined = " ".join(part for part in parts if part)
            if joined:
                return joined
        return format_result_value(result)

    @staticmethod
    def _item_call(item: dict[str, Any]) -> tuple[Entry | None, str | None]:
        """The CALL entry an item describes, and the label its result reuses."""
        kind = item.get("type")
        if kind == "command_execution":
            command = item.get("command")
            text = command if isinstance(command, str) else format_result_value(command)
            label = f"exec: {_short_codex_command(text)}" if text else "exec"
            return Entry(kind="CALL", tool="exec", text=text), label
        if kind == "mcp_tool_call":
            server = item.get("server")
            tool = item.get("tool")
            name = (
                "/".join(part for part in (server, tool) if isinstance(part, str) and part) or "mcp"
            )
            arguments = item.get("arguments")
            return (
                Entry(
                    kind="CALL",
                    tool=name,
                    text=format_tool_input(arguments),
                    is_wait=is_hub_wait_tool(name, arguments),
                ),
                name,
            )
        if kind == "file_change":
            changes = item.get("changes")
            paths = (
                [
                    change["path"]
                    for change in changes
                    if isinstance(change, dict) and isinstance(change.get("path"), str)
                ]
                if isinstance(changes, list)
                else []
            )
            return Entry(kind="CALL", tool="apply_patch", text=", ".join(paths)), "apply_patch"
        if kind == "web_search":
            query = item.get("query")
            text = query if isinstance(query, str) else format_result_value(query)
            return Entry(kind="CALL", tool="web_search", text=text), "web_search"
        return None, None

    def _item_result(self, item: dict[str, Any], label: str | None) -> Entry | None:
        """The ok/ERR entry for a completed item, matched to ``label``."""
        kind = item.get("type")
        status = item.get("status")
        status = status if isinstance(status, str) else ""
        if kind == "command_execution":
            output = item.get("aggregated_output")
            body = output if isinstance(output, str) else format_result_value(output)
            exit_code = item.get("exit_code")
            is_error = status in ("failed", "declined")
            meta: list[str] = []
            if isinstance(exit_code, int) and not isinstance(exit_code, bool):
                is_error = is_error or exit_code != 0
                if exit_code != 0:
                    meta.append(f"exit {exit_code}")
            duration = item.get("duration_ms")
            if isinstance(duration, int) and not isinstance(duration, bool):
                meta.append(f"{duration}ms")
            prefix = f"({', '.join(meta)})" if meta else ""
            detail = " ".join(part for part in (prefix, body.strip()) if part)
            return Entry(kind="ERR" if is_error else "ok", tool=label, text=detail)
        if kind == "mcp_tool_call":
            error = item.get("error")
            is_error = status in ("failed", "declined") or bool(error)
            if is_error:
                message = error.get("message") if isinstance(error, dict) else None
                if isinstance(message, str) and message.strip():
                    body = message
                else:
                    # A rejected hub call can carry no error.message: the
                    # rejection text is in the tool result's content (#904).
                    body = self._mcp_result_text(item.get("result"))
                    if not body:
                        body = format_result_value(error)
            else:
                body = self._mcp_result_text(item.get("result"))
            return Entry(
                kind="ERR" if is_error else "ok",
                tool=label,
                text=body,
                is_wait=is_hub_wait_tool(label or "", item.get("arguments")),
            )
        if kind == "file_change":
            is_error = status in ("failed", "declined")
            return Entry(kind="ERR" if is_error else "ok", tool=label, text=status)
        if kind == "web_search":
            return Entry(kind="ok", tool=label)
        return None

    def feed(self, line: str) -> list[Entry]:
        if not line.strip():
            return []
        parsed, obj = _try_parse_json(line)
        if not parsed or not isinstance(obj, dict):
            return [Entry(kind="RAW", text=line)]

        event_type = obj.get("type")
        if event_type in ("thread.started", "turn.started", "turn.completed"):
            return []
        if event_type == "turn.failed":
            error = obj.get("error")
            message = error.get("message") if isinstance(error, dict) else None
            body = message if isinstance(message, str) else format_result_value(error)
            return [Entry(kind="ERR", text=body)]
        if event_type == "error":
            message = obj.get("message")
            body = message if isinstance(message, str) else format_result_value(obj)
            return [Entry(kind="ERR", text=body)]
        if event_type not in ("item.started", "item.updated", "item.completed"):
            return [Entry(kind="RAW", text=line)]

        item = obj.get("item")
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            return [Entry(kind="RAW", text=line)]
        item_type = item["type"]
        if item_type == "agent_message":
            text = item.get("text")
            if event_type != "item.completed" or not isinstance(text, str) or not text.strip():
                return []
            return [Entry(kind="TEXT", text=text)]
        if item_type == "reasoning":
            return []

        call, label = self._item_call(item)
        if call is None:
            return [Entry(kind="RAW", text=line)]
        item_id = item.get("id")
        item_id = item_id if isinstance(item_id, str) else ""
        if event_type == "item.started":
            if item_id:
                self._started_items.add(item_id)
            return [call]
        if event_type == "item.updated":
            return []
        entries: list[Entry] = []
        if not item_id or item_id not in self._started_items:
            entries.append(call)
        if item_id:
            self._started_items.discard(item_id)
        result = self._item_result(item, label)
        if result is not None:
            entries.append(result)
        return entries


class CodexParser(HarnessParser):
    """Codex logs in text format, ``--json`` format, or both in one log.

    A launch writes JSON events to stdout while Codex still writes diagnostics
    to stderr, which shares the log, so both kinds of line appear in one file.
    Each line is routed on its own: known thread events to
    :class:`CodexJsonParser`, everything else to :class:`CodexTextParser`.
    """

    name = "codex"

    def __init__(self) -> None:
        self._text = CodexTextParser()
        self._json = CodexJsonParser()

    @staticmethod
    def _is_json_event(line: str) -> bool:
        parsed, obj = _try_parse_json(line)
        return bool(
            parsed
            and isinstance(obj, dict)
            and isinstance(obj.get("type"), str)
            and obj["type"] in _CODEX_JSON_EVENT_TYPES
        )

    @property
    def in_exec_output(self) -> bool:
        return self._text.in_exec_output

    @property
    def has_idle_pending(self) -> bool:
        return self._text.has_idle_pending or self._json.has_idle_pending

    def feed(self, line: str) -> list[Entry]:
        if self._text.in_exec_output or not self._is_json_event(line):
            # Text exec output can itself contain a line that looks like a
            # JSON event; it belongs to the command's output, not the stream.
            return self._text.feed(line)
        # Keep file order: whatever the text parser buffered came before this
        # event, so flush it first (a mixed log need not repeat a launcher line).
        return [*self._text.flush(), *self._json.feed(line)]

    def feed_split(self, line: str) -> tuple[list[Entry], list[Entry]]:
        if self._text.in_exec_output or not self._is_json_event(line):
            return self._text.feed_split(line)
        return self._text.flush(), self._json.feed(line)

    def flush(self) -> list[Entry]:
        return [*self._text.flush(), *self._json.flush()]

    def flush_idle(self) -> list[Entry]:
        return [*self._text.flush_idle(), *self._json.flush_idle()]


class DevinParser(HarnessParser):
    """Best-effort parser for Devin logs (JSONL if present, otherwise raw text)."""

    name = "devin"

    def feed(self, line: str) -> list[Entry]:
        if not line.strip():
            return []
        parsed, obj = _try_parse_json(line)
        if not parsed or not isinstance(obj, dict):
            return [Entry(kind="RAW", text=line)]
        ts = iso_to_hms(obj.get("timestamp")) or ms_to_hms(obj.get("timestamp"))
        record_type = obj.get("type")
        if not isinstance(record_type, str):
            return [Entry(kind="RAW", text=line, timestamp=ts)]
        if record_type == "text" and isinstance(obj.get("text"), str) and obj["text"].strip():
            return [Entry(kind="TEXT", text=obj["text"], timestamp=ts)]
        if record_type == "tool_use" and isinstance(obj.get("name"), str):
            name = obj["name"]
            inp = obj.get("input")
            return [
                Entry(
                    kind="CALL",
                    tool=name,
                    text=format_tool_input(inp),
                    timestamp=ts,
                    is_wait=is_hub_wait_tool(name, inp),
                )
            ]
        if record_type == "tool_result":
            is_error = bool(obj.get("is_error", False))
            return [
                Entry(
                    kind="ERR" if is_error else "ok",
                    text=format_result_value(obj.get("content")),
                    timestamp=ts,
                )
            ]
        return [Entry(kind="RAW", text=line, timestamp=ts)]


def make_parser(harness: str) -> HarnessParser:
    """Instantiate the parser for a normalized harness name."""
    if harness == "claude-code":
        return ClaudeCodeParser()
    if harness == "opencode":
        return OpenCodeParser()
    if harness == "codex":
        return CodexParser()
    if harness == "antigravity":
        return AntiGravityParser()
    if harness == "devin":
        return DevinParser()
    return HarnessParser()


def sniff_harness(line: str) -> str | None:
    """Infer a harness from a log line when no launcher line or override was given."""
    if _CODEX_HEADER_RE.match(line):
        return "codex"
    parsed, obj = _try_parse_json(line)
    if not parsed or not isinstance(obj, dict):
        return None
    record_type = obj.get("type")
    if isinstance(record_type, str) and record_type in _CODEX_JSON_DETECT_TYPES:
        return "codex"
    event = obj.get("event")
    if isinstance(event, str) and event in _ANTIGRAVITY_DETECT_EVENTS:
        return "antigravity"
    if "sessionID" in obj or (
        isinstance(record_type, str)
        and record_type in _OPENCODE_DETECT_TYPES
        and isinstance(obj.get("part"), dict)
    ):
        return "opencode"
    if (
        (isinstance(record_type, str) and record_type in _CLAUDE_DETECT_TYPES)
        or "session_id" in obj
        or "sessionId" in obj
    ):
        return "claude-code"
    return None


def _is_genuine_launcher_line(line: str, parser: HarnessParser) -> bool:
    """Distinguish real launcher lines from captured pytest output inside Codex exec."""
    if not line.startswith(_LAUNCHER_PREFIX):
        return False
    if not parser.in_exec_output:
        return True
    if _LAUNCHER_PID_RE.search(line):
        return True
    if line.startswith(_LAUNCHER_SUPERVISOR_PREFIXES):
        return True
    return bool(_LAUNCHER_RELEASED_RE.match(line))


class LogStreamProcessor:
    """Stateful line processor that handles launcher switches and wait filtering."""

    def __init__(
        self,
        *,
        harness_override: str | None = None,
        hide_waits: bool = False,
    ) -> None:
        self._harness_override = harness_override
        self._hide_waits = hide_waits
        self._parser: HarnessParser = (
            make_parser(harness_override) if harness_override else HarnessParser()
        )

    @property
    def harness(self) -> str:
        return self._parser.name

    def _filter(self, entries: Iterable[Entry]) -> list[Entry]:
        if not self._hide_waits:
            return list(entries)
        return [entry for entry in entries if not entry.is_wait]

    def feed_line(self, line: str) -> list[Entry]:
        flushed, new = self.feed_line_split(line)
        return [*flushed, *new]

    def feed_line_split(self, line: str) -> tuple[list[Entry], list[Entry]]:
        if _is_genuine_launcher_line(line, self._parser):
            # A mid-stream conversation line is injected while the current harness
            # process is still running (e.g. inside Codex's startup header), so do
            # not flush or reset the active parser state for it.
            if line.startswith("agent-launcher: conversation "):
                return [], [Entry(kind="LAUNCH", text=line.removeprefix(_LAUNCHER_PREFIX))]
            flushed = self._parser.flush()
            launch_match = _LAUNCH_ACTION_RE.match(line)
            if launch_match and self._harness_override is None:
                detected = launch_match.group(2)
                self._parser = make_parser(detected)
            return self._filter(flushed), [
                Entry(kind="LAUNCH", text=line.removeprefix(_LAUNCHER_PREFIX))
            ]

        if self._harness_override is None and self._parser.name == "unknown":
            guessed = sniff_harness(line)
            if guessed is not None:
                self._parser = make_parser(guessed)

        flushed, new = self._parser.feed_split(line)
        return self._filter(flushed), self._filter(new)

    @property
    def has_idle_pending(self) -> bool:
        return self._parser.has_idle_pending

    def flush(self) -> list[Entry]:
        return self._filter(self._parser.flush())

    def flush_idle(self) -> list[Entry]:
        return self._filter(self._parser.flush_idle())


def _valid_conversation_id(value: str) -> bool:
    return (
        bool(value)
        and value not in ("pending", ".", "..")
        and bool(_SAFE_CONVERSATION_ID_RE.fullmatch(value))
    )


def resolve_claude_transcript(
    log_path: Path,
    *,
    claude_config_dir: Path | None = None,
) -> Path | None:
    """Locate the Claude Code session transcript referenced by ``log_path``."""
    if not log_path.is_file():
        return None
    conversation_id: str | None = None
    in_claude = False
    with log_path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.rstrip("\r\n")
            launch_match = _LAUNCH_ACTION_RE.match(line)
            if launch_match:
                in_claude = launch_match.group(2) == "claude-code"
                if in_claude:
                    conv = _LAUNCHER_CONVERSATION_RE.search(launch_match.group(3))
                    if conv and _valid_conversation_id(conv.group(1)):
                        conversation_id = conv.group(1)
                continue
            if in_claude and line.startswith("agent-launcher: conversation "):
                parts = line.removeprefix("agent-launcher: conversation ").strip().split()
                if parts and _valid_conversation_id(parts[0]):
                    conversation_id = parts[0]

    if not conversation_id:
        return None

    if claude_config_dir is None:
        env_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
        claude_config_dir = Path(env_dir) if env_dir else Path.home() / ".claude"
    projects_dir = claude_config_dir / "projects"
    if not projects_dir.is_dir():
        return None
    matches = sorted(projects_dir.glob(f"*/{conversation_id}.jsonl"))
    return matches[-1] if matches else None


def stream_log(
    path: Path,
    *,
    output: TextIO,
    err: TextIO,
    harness: str | None = None,
    follow: bool = False,
    tail: int | None = None,
    full: bool = False,
    hide_waits: bool = False,
    poll_interval: float = DEFAULT_POLL_INTERVAL_S,
    idle_flush_s: float = DEFAULT_IDLE_FLUSH_S,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Read (and optionally follow) ``path`` and print formatted entries to ``output``."""

    def stopping() -> bool:
        return bool(should_stop and should_stop())

    safe_path = sanitize_single_line(str(path))
    if not path.exists():
        if not follow:
            print(f"error: log file not found: {safe_path}", file=err, flush=True)
            return 1
        print(f"Waiting for {safe_path}...", file=err, flush=True)
        try:
            while not path.exists():
                if stopping():
                    return 0
                time.sleep(poll_interval)
        except KeyboardInterrupt:
            return 0

    processor = LogStreamProcessor(harness_override=harness, hide_waits=hide_waits)
    tail_buffer: deque[str] | None = deque(maxlen=tail) if tail is not None else None
    reached_first_eof = False
    emitted_initial = False
    saw_post_tail_bytes = False
    pending_bytes = b""
    offset = 0
    idle_since: float | None = None

    def emit(entries: Iterable[Entry]) -> None:
        for entry in entries:
            rendered = format_entry(entry, full=full)
            if tail_buffer is not None and not emitted_initial:
                tail_buffer.append(rendered)
            else:
                print(rendered, file=output, flush=True)

    def flush_tail_buffer() -> None:
        nonlocal emitted_initial
        if emitted_initial:
            return
        emitted_initial = True
        if tail_buffer is not None:
            for rendered in tail_buffer:
                print(rendered, file=output, flush=True)
            tail_buffer.clear()

    def process_bytes(chunk: bytes) -> None:
        nonlocal pending_bytes
        pending_bytes += chunk
        while b"\n" in pending_bytes:
            raw_line, pending_bytes = pending_bytes.split(b"\n", 1)
            line = raw_line.rstrip(b"\r").decode("utf-8", errors="replace")
            if reached_first_eof and not emitted_initial:
                flushed, new = processor.feed_line_split(line)
                if flushed:
                    emit(flushed)
                    flush_tail_buffer()
                if new:
                    flush_tail_buffer()
                    emit(new)
                elif not processor.has_idle_pending:
                    flush_tail_buffer()
            else:
                emit(processor.feed_line(line))

    with path.open("rb") as handle:
        try:
            while True:
                chunk = handle.read(65536)
                if chunk:
                    idle_since = None
                    offset += len(chunk)
                    if reached_first_eof:
                        saw_post_tail_bytes = True
                    process_bytes(chunk)
                    continue

                if not follow:
                    if pending_bytes:
                        line = pending_bytes.rstrip(b"\r").decode("utf-8", errors="replace")
                        pending_bytes = b""
                        emit(processor.feed_line(line))
                    emit(processor.flush())
                    flush_tail_buffer()
                    return 0

                reached_first_eof = True
                if not pending_bytes and processor.has_idle_pending:
                    now = time.monotonic()
                    if idle_since is None:
                        idle_since = now
                    if now - idle_since >= idle_flush_s:
                        emit(processor.flush_idle())
                        idle_since = None
                        flush_tail_buffer()
                else:
                    idle_since = None
                    flush_tail_buffer()

                if stopping():
                    if not pending_bytes and (tail != 0 or saw_post_tail_bytes):
                        emit(processor.flush())
                    flush_tail_buffer()
                    return 0

                time.sleep(poll_interval)
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                if size < offset:
                    # Log file was truncated; restart cleanly from the beginning.
                    handle.seek(0)
                    offset = 0
                    pending_bytes = b""
                    idle_since = None
                    processor = LogStreamProcessor(harness_override=harness, hide_waits=hide_waits)
        except KeyboardInterrupt:
            if not pending_bytes and (tail != 0 or saw_post_tail_bytes):
                emit(processor.flush())
            flush_tail_buffer()
            return 0


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected integer, got {value!r}") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {parsed}")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="view-agent-log.py",
        description=(
            "Pretty-print and optionally follow a robomate agent log file "
            "(<run_dir>/logs/<agent>.log) or Claude Code session transcript."
        ),
    )
    parser.add_argument(
        "log_file",
        nargs="?",
        help="Path to an agent log file or Claude Code session transcript.",
    )
    parser.add_argument(
        "--run-dir",
        nargs=2,
        metavar=("DIR", "AGENT"),
        help="Read <DIR>/logs/<AGENT>.log.",
    )
    parser.add_argument(
        "-f",
        "--follow",
        action="store_true",
        help="Follow appended output; wait if the file does not exist yet.",
    )
    parser.add_argument(
        "-n",
        "--tail",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="Show only the last N formatted entries from existing content.",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help=f"Show full entries instead of truncating around {DEFAULT_MAX_CHARS} characters.",
    )
    parser.add_argument(
        "--harness",
        choices=("auto", *SUPPORTED_HARNESSES),
        default="auto",
        help="Override harness auto-detection (default: auto).",
    )
    parser.add_argument(
        "--hide-waits",
        action="store_true",
        help="Hide hub wait calls (await_assignment, wait_for_event), their results, and progress.",
    )
    parser.add_argument(
        "--transcript",
        action="store_true",
        help=(
            "Resolve and read the Claude Code session transcript "
            "(~/.claude/projects/*/<conversation>.jsonl) named by the log file."
        ),
    )
    return parser


def resolve_target_path(args: argparse.Namespace, parser: argparse.ArgumentParser) -> Path:
    if args.log_file and args.run_dir:
        parser.error("pass either LOG_FILE or --run-dir DIR AGENT, not both")
    if not args.log_file and not args.run_dir:
        parser.error("pass LOG_FILE or --run-dir DIR AGENT")
    if args.run_dir:
        run_dir, agent = args.run_dir
        if (
            not agent
            or Path(agent).name != agent
            or "/" in agent
            or "\\" in agent
            or agent in (".", "..")
        ):
            parser.error(f"invalid agent name: {sanitize_single_line(agent)!r}")
        return Path(run_dir) / "logs" / f"{agent}.log"
    return Path(args.log_file)


def main(argv: list[str] | None = None) -> int:
    escape_unencodable_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    target = resolve_target_path(args, parser)
    harness_override = None if args.harness == "auto" else args.harness

    if args.transcript:
        transcript = resolve_claude_transcript(target)
        if transcript is None:
            print(
                f"error: no Claude Code session transcript found for "
                f"{sanitize_single_line(str(target))}",
                file=sys.stderr,
                flush=True,
            )
            return 1
        target = transcript
        if harness_override is None:
            harness_override = "claude-code"

    try:
        return stream_log(
            target,
            output=sys.stdout,
            err=sys.stderr,
            harness=harness_override,
            follow=args.follow,
            tail=args.tail,
            full=args.full,
            hide_waits=args.hide_waits,
        )
    except KeyboardInterrupt:
        return 0
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
