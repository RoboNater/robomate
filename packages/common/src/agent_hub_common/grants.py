"""Operator-issued single-use join grants and start-from ref validation (#809).

Kept free of pydantic and heavy imports so `import robomate.cli` stays fast (#647).
"""

from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from dataclasses import dataclass
from typing import Literal

GRANT_PREFIX = "rbm-join:"
SESSION_TOKEN_PREFIX = "rbm-sess-"
# 32 unambiguous uppercase alphanumeric characters (excludes 0/O and 1/I/L)
# so 6-character codes are easy to type accurately without copy/paste.
SHORT_GRANT_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
SHORT_GRANT_LENGTH = 6

DEFAULT_GRANT_TTL_S = 600
MIN_GRANT_TTL_S = 10
MAX_GRANT_TTL_S = 3600

_SHORT_CODE_RE = re.compile(r"^[A-Za-z0-9]{4,6}$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_HUB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SECURE_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_TTL_PART_RE = re.compile(r"(\d+)([hms]?)")
_START_FROM_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//")


@dataclass(frozen=True, slots=True)
class ParsedGrant:
    """Normalized components of a grant token pasted by the operator."""

    kind: Literal["short", "secure"]
    hub_id: str | None
    secret: str
    normalized: str


def generate_short_code() -> str:
    """Generate a 6-character unambiguous uppercase alphanumeric join code."""

    return "".join(secrets.choice(SHORT_GRANT_ALPHABET) for _ in range(SHORT_GRANT_LENGTH))


def generate_secure_secret() -> str:
    """Generate a cryptographically random UUIDv4 grant secret."""

    return str(uuid.UUID(bytes=secrets.token_bytes(16), version=4))


def generate_session_token() -> str:
    """Generate a high-entropy in-memory session credential returned on grant redemption."""

    return f"{SESSION_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def format_secure_grant(hub_id: str, secret: str) -> str:
    """Format a self-locating secure grant string carrying hub_id and secret."""

    return f"{GRANT_PREFIX}{hub_id}:{secret}"


def format_join_phrase(grant: str, name: str, role: str) -> str:
    """Format the ready-to-type harness join instruction for the operator."""

    return f"join robomate with grant {grant} as {name}, {role}"


def hash_grant_secret(secret: str) -> str:
    """Return the SHA-256 hex digest stored in SQLite for a grant secret."""

    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def hash_session_token(token: str) -> str:
    """Return the SHA-256 hex digest stored in SQLite for a session credential."""

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_grant_token(raw: str) -> ParsedGrant:
    """Parse and normalize a short join code or `rbm-join:<hub_id>:<secret>` grant."""

    if not isinstance(raw, str):
        raise ValueError("join_grant must be a string")
    stripped = raw.strip()
    if not stripped or len(stripped) > 256:
        raise ValueError(
            "invalid join grant format; paste the short code or "
            "rbm-join:<hub_id>:<token> printed by robomate grant"
        )
    if stripped.lower().startswith(GRANT_PREFIX):
        rest = stripped[len(GRANT_PREFIX) :]
        hub_id, sep, secret = rest.partition(":")
        if not sep or not _HUB_ID_RE.fullmatch(hub_id) or not _SECURE_SECRET_RE.fullmatch(secret):
            raise ValueError(
                "invalid join grant format; expected rbm-join:<hub_id>:<token> "
                "or a 6-character code from robomate grant"
            )
        norm_secret = secret.lower() if _UUID_RE.fullmatch(secret) else secret
        return ParsedGrant(
            kind="secure",
            hub_id=hub_id,
            secret=norm_secret,
            normalized=format_secure_grant(hub_id, norm_secret),
        )
    if _SHORT_CODE_RE.fullmatch(stripped):
        upper = stripped.upper()
        return ParsedGrant(kind="short", hub_id=None, secret=upper, normalized=upper)
    if _UUID_RE.fullmatch(stripped):
        lower = stripped.lower()
        return ParsedGrant(kind="secure", hub_id=None, secret=lower, normalized=lower)
    raise ValueError(
        "invalid join grant format; paste the short code or "
        "rbm-join:<hub_id>:<token> printed by robomate grant"
    )


def parse_ttl_seconds(raw: str | int) -> int:
    """Parse a grant TTL such as `10m`, `300s`, `1h`, or integer seconds."""

    if isinstance(raw, bool):
        raise ValueError("ttl must be a duration such as 10m or 300s")
    if isinstance(raw, int):
        total = raw
    elif isinstance(raw, str):
        text = raw.strip().lower()
        if not text:
            raise ValueError("ttl must not be empty; use a duration such as 10m or 300s")
        pos = 0
        total = 0
        for match in _TTL_PART_RE.finditer(text):
            if match.start() != pos:
                raise ValueError(
                    f"invalid ttl {raw!r}; use seconds or units like 5m, 10m, 300s, or 1h"
                )
            amount = int(match.group(1))
            unit = match.group(2)
            if unit == "h":
                total += amount * 3600
            elif unit == "m":
                total += amount * 60
            else:
                total += amount
            pos = match.end()
        if pos != len(text):
            raise ValueError(f"invalid ttl {raw!r}; use seconds or units like 5m, 10m, 300s, or 1h")
    else:
        raise ValueError("ttl must be a duration such as 10m or 300s")
    if total < MIN_GRANT_TTL_S or total > MAX_GRANT_TTL_S:
        raise ValueError(
            f"ttl must be between {MIN_GRANT_TTL_S}s and {MAX_GRANT_TTL_S}s (got {total}s)"
        )
    return total


def validate_start_from(ref: str) -> str:
    """Validate a git branch name or commit SHA passed as `start_from`."""

    if not isinstance(ref, str):
        raise ValueError("start_from must be a non-empty git branch name or commit SHA")
    cleaned = ref.strip()
    if (
        not cleaned
        or len(cleaned) > 256
        or cleaned.startswith(("-", "/"))
        or cleaned.endswith(("/", ".", ".lock"))
        or _START_FROM_FORBIDDEN_RE.search(cleaned)
    ):
        raise ValueError(
            f"invalid start_from ref {ref!r}; use a git branch name or commit SHA "
            "without spaces, leading '-', or ref-syntax metacharacters"
        )
    return cleaned
