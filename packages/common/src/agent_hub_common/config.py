"""Environment-backed configuration shared by hub processes."""

from __future__ import annotations

import ipaddress
import logging
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from typing import TYPE_CHECKING

from .constants import UNKNOWN
from .logging_setup import default_log_file
from .registry import operator_token_path

if TYPE_CHECKING:
    from .models import AgentProfile

logger = logging.getLogger(__name__)

# A bind address that means "every interface" is never dialable, so the
# advertised URL has to be supplied separately. Unspecified IP literals are
# detected by value; "*" is a spelling no IP parser accepts.
WILDCARD_HOST_ALIAS = "*"

DEFAULT_WAIT_S = 120.0
DEFAULT_MAX_WAIT_S = 1800.0
DEFAULT_LOST_AFTER_S = 180.0
DEFAULT_SWEEP_INTERVAL_S = 10.0
DEFAULT_EVENT_LEASE_S = 600.0
DEFAULT_CALL_LOG_RETAIN_RUNS = 20
DEFAULT_CALL_LOG_RETAIN_DAYS = 30

# How the guides directory was chosen (#814). The manifest records one of
# these so a reviewer can tell an explicit override from the default that
# ships with the hub code or an editable workspace.
GUIDES_SOURCE_ENV = "HUB_GUIDES_DIR"
GUIDES_SOURCE_BUNDLED = "bundled"
GUIDES_SOURCE_EDITABLE = "editable"
GUIDES_SOURCE_STATE = "state"
GUIDES_SOURCE_UNKNOWN = "unknown"


# The standard logging level names `HUB_LOG_LEVEL` accepts (#652), in the
# order they are reported back in an error message.
LOG_LEVEL_NAMES = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

_FLAG_VALUES = {
    "": False,
    "0": False,
    "false": False,
    "off": False,
    "no": False,
    "1": True,
    "true": True,
    "on": True,
    "yes": True,
}

_HostAddress = ipaddress.IPv4Address | ipaddress.IPv6Address | None


class ConfigurationError(ValueError):
    """Raised when a hub environment variable is invalid."""


def _path(value: str, base: Path) -> Path:
    """Resolve a configured path, treating a relative value as base-relative."""

    path = Path(value).expanduser()
    return path if path.is_absolute() else base / path


def _host_address(host: str) -> _HostAddress:
    """Parse a bind host as an IP literal, tolerating IPv6 brackets."""

    literal = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        return ipaddress.ip_address(literal)
    except ValueError:
        return None


def _authority(host: str, address: _HostAddress, port: int) -> str:
    """Render a normalized bind host as a URL authority."""

    if isinstance(address, ipaddress.IPv6Address):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _positive_seconds(env: Mapping[str, str], name: str, default: float) -> float:
    """Read a duration in seconds, rejecting values that would disable waiting."""

    raw = env.get(name)
    if raw is None:
        return default
    try:
        seconds = float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number of seconds") from exc
    if not math.isfinite(seconds) or seconds <= 0:
        raise ConfigurationError(f"{name} must be finite and greater than zero")
    return seconds


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    """Read a positive whole-number setting, rejecting zero or negative values."""

    raw = env.get(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a positive integer") from exc
    if value <= 0:
        raise ConfigurationError(f"{name} must be a positive integer")
    return value


def _declared(env: Mapping[str, str], *names: str) -> str:
    """Return the first non-blank value among `names`, else `unknown`."""

    for name in names:
        value = env.get(name, "").strip()
        if value:
            return value
    return UNKNOWN


def parse_log_level(value: str) -> str:
    """The canonical name of a standard logging level, matched case-insensitively."""

    name = value.strip().upper()
    if name not in LOG_LEVEL_NAMES:
        raise ConfigurationError(
            f"HUB_LOG_LEVEL must be one of {', '.join(LOG_LEVEL_NAMES)} "
            f"(case-insensitive), got {value!r}"
        )
    return name


def log_level_from_env(env: Mapping[str, str]) -> str:
    """The configured hub log level; a blank export means the default (#652).

    `from_env` and the `hub` entry point's provisional stderr setup read it
    here, so there is one parse path for the value.
    """

    raw = env.get("HUB_LOG_LEVEL", "").strip()
    return "INFO" if not raw else parse_log_level(raw)


def profile_from_env(environ: Mapping[str, str] | None = None) -> AgentProfile:
    """Read the worker identity profile its launcher configured (spec §4.3).

    Every field the launcher leaves unset is `unknown` rather than inferred from
    the host: a guessed harness would satisfy role policy by luck, which is what
    the profile exists to stop. `AGENT_RUNTIME`, the Step 4 name for the
    harness, is still honoured when `HUB_HARNESS` is unset.
    """

    # The models module imports pydantic; defer it so `import robomate.cli`
    # (which never builds a profile) stays light (#647).
    from .models import AgentProfile, ModelSource

    env = os.environ if environ is None else environ
    harness = _declared(env, "HUB_HARNESS", "AGENT_RUNTIME")
    model = _declared(env, "HUB_MODEL")
    effort = _declared(env, "HUB_EFFORT")
    capabilities = (item.strip() for item in env.get("HUB_CAPABILITIES", "").split(","))
    return AgentProfile(
        harness=harness,
        harness_source=ModelSource.UNKNOWN if harness == UNKNOWN else ModelSource.ENV,
        harness_version=_declared(env, "HUB_HARNESS_VERSION"),
        provider=_declared(env, "HUB_PROVIDER"),
        model=model,
        model_source=ModelSource.UNKNOWN if model == UNKNOWN else ModelSource.ENV,
        capabilities=tuple(dict.fromkeys(item for item in capabilities if item)),
        effort=effort,
        effort_source=ModelSource.UNKNOWN if effort == UNKNOWN else ModelSource.ENV,
    )


def _default_state_dir(env: Mapping[str, str]) -> Path:
    xdg_state_home = env.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg_state_home).expanduser() if xdg_state_home else Path()
    if not base.is_absolute():
        # The XDG base-directory specification declares a relative
        # XDG_STATE_HOME invalid and requires the default to be used instead.
        if xdg_state_home:
            logger.warning(
                "Ignoring relative XDG_STATE_HOME %r; using the default state directory",
                xdg_state_home,
            )
        base = Path.home() / ".local" / "state"
    return base / "agent-hub"


def _default_guides_dir(state_dir: Path) -> tuple[Path, str]:
    """Locate the guides bundled with the tool or the editable workspace (spec §6).

    The workspace's virtual root has no installed distribution. Its common
    package sits at `packages/common/src/agent_hub_common/`, four levels
    below the checkout. A standalone component can still use HUB_GUIDES_DIR
    to supply its guides explicitly.

    The second value names how the directory was chosen (#814): `bundled`
    (installed tool assets), `editable` (a workspace checkout) or `state`
    (the fallback outside both).
    """

    try:
        tool = distribution("robomate")
    except PackageNotFoundError:
        pass
    else:
        bundled = Path(str(tool.locate_file("robomate_assets/guides")))
        if bundled.is_dir():
            return bundled, GUIDES_SOURCE_BUNDLED

    parents = Path(__file__).resolve().parents
    root = parents[4] if len(parents) > 4 else None
    if root is not None and (root / "pyproject.toml").is_file():
        return root / "guides", GUIDES_SOURCE_EDITABLE
    return state_dir / "guides", GUIDES_SOURCE_STATE


def _state_dir(env: Mapping[str, str]) -> Path:
    raw_state_dir = env.get("HUB_STATE_DIR", "").strip()
    if not raw_state_dir:
        return _default_state_dir(env)
    state_dir = Path(raw_state_dir).expanduser()
    if not state_dir.is_absolute():
        raise ConfigurationError(
            f"HUB_STATE_DIR must be an absolute path, got {raw_state_dir!r}; "
            "a relative state directory changes with the working directory"
        )
    return state_dir


@dataclass(frozen=True, slots=True)
class HubSettings:
    """Settings for the HTTP hub and its durable state."""

    host: str
    port: int
    public_url: str
    state_dir: Path
    database_path: Path
    token: str | None
    token_file: Path
    # Role guides are repo content served over HTTP, not durable state: the hub
    # only reads them (§4.2).
    guides_dir: Path
    # How `guides_dir` was chosen (#814): HUB_GUIDES_DIR, bundled, editable or
    # state. Recorded in run manifests so the served guide source is visible.
    guides_source: str = GUIDES_SOURCE_UNKNOWN
    # Blocking calls are bounded so no agent ever spins: a held request returns
    # empty at the deadline and the caller is told to call again.
    default_wait_s: float = 120.0
    max_wait_s: float = DEFAULT_MAX_WAIT_S
    # Liveness comes from worker-mcp's timer, independently of LLM tool calls.
    lost_after_s: float = DEFAULT_LOST_AFTER_S
    sweep_interval_s: float = 10.0
    event_lease_s: float = DEFAULT_EVENT_LEASE_S
    # Per-call byte accounting (#78) is off unless asked for: rows in the
    # `call_log` table, plus an optional raw JSONL stream.
    call_accounting: bool = False
    call_log_jsonl: Path | None = None
    # Bounded call_log retention (#23): keep at most this many terminal
    # workflows and drop rows older than this many days when pruned.
    call_log_retain_runs: int = DEFAULT_CALL_LOG_RETAIN_RUNS
    call_log_retain_days: int = DEFAULT_CALL_LOG_RETAIN_DAYS
    # The operator credential `robomate up` creates beside the machine registry
    # (#128). The hub only reads it; None, or a file that does not exist,
    # leaves every operator-only method refused.
    operator_token_file: Path | None = None
    # Host pause detection (#19, #205, #368): detects wall/monotonic discontinuities
    # and grants a resume grace period before expiring leases or marking agents lost.
    detect_host_pauses: bool = True
    # Hub logging (#652): the level both entry points apply to the root and
    # uvicorn loggers, and the persistent log file beside the other state
    # artifacts; None disables the file (`HUB_LOG_FILE=-`).
    log_level: str = "INFO"
    log_file: Path | None = None

    def bounded_wait(self, requested: float | None, *, max_hold_s: float | None = None) -> float:
        """Clamp a caller-requested hold to the configured ceiling."""

        seconds = self.default_wait_s if requested is None else requested
        ceiling = self.max_wait_s if max_hold_s is None else min(self.max_wait_s, max_hold_s)
        return float(max(0.0, min(seconds, ceiling)))

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> HubSettings:
        env = os.environ if environ is None else environ
        raw_host = env.get("HUB_HOST", "127.0.0.1").strip()
        if not raw_host:
            raise ConfigurationError("HUB_HOST cannot be empty")
        # An IP literal is stored in the only form the socket resolver accepts:
        # unbracketed and compressed. Brackets go back on for URL authorities.
        address = _host_address(raw_host)
        host = raw_host if address is None else address.compressed

        raw_port = env.get("HUB_PORT", "8420")
        try:
            port = int(raw_port)
        except ValueError as exc:
            raise ConfigurationError("HUB_PORT must be an integer") from exc
        if not 1 <= port <= 65535:
            raise ConfigurationError("HUB_PORT must be between 1 and 65535")

        # The bind address and the advertised address are different concepts;
        # deriving one from the other is only correct for a specific interface.
        raw_public_url = env.get("HUB_PUBLIC_URL")
        if raw_public_url is None:
            if host == WILDCARD_HOST_ALIAS or (address is not None and address.is_unspecified):
                raise ConfigurationError(
                    f"HUB_PUBLIC_URL must be set when HUB_HOST is the wildcard address "
                    f"{raw_host}; workers cannot dial a bind address"
                )
            public_url = f"http://{_authority(host, address, port)}"
        else:
            public_url = raw_public_url.strip().rstrip("/")
            if not public_url.startswith(("http://", "https://")):
                raise ConfigurationError("HUB_PUBLIC_URL must be an http(s) URL")

        token = env.get("HUB_TOKEN")
        if token is not None:
            token = token.strip()
            if not token:
                raise ConfigurationError("HUB_TOKEN cannot be empty")

        # Durable state is anchored to an absolute directory and never to the
        # working directory, so an MCP client that picks its own cwd still
        # finds the database and token of the previous run.
        state_dir = _state_dir(env)

        # The guides directory is read-only content rather than state, but it is
        # subject to the same rule: nothing is resolved against the working
        # directory, which an MCP client picks for itself.
        raw_guides_dir = env.get("HUB_GUIDES_DIR", "").strip()
        if not raw_guides_dir:
            guides_dir, guides_source = _default_guides_dir(state_dir)
        else:
            guides_dir = Path(raw_guides_dir).expanduser()
            if not guides_dir.is_absolute():
                raise ConfigurationError(
                    f"HUB_GUIDES_DIR must be an absolute path, got {raw_guides_dir!r}; "
                    "a relative guides directory changes with the working directory"
                )
            guides_source = GUIDES_SOURCE_ENV

        default_wait_s = _positive_seconds(env, "HUB_DEFAULT_WAIT_S", DEFAULT_WAIT_S)
        max_wait_s = _positive_seconds(env, "HUB_MAX_WAIT_S", DEFAULT_MAX_WAIT_S)
        if max_wait_s < default_wait_s:
            raise ConfigurationError(
                "HUB_MAX_WAIT_S must be at least HUB_DEFAULT_WAIT_S; "
                "the ceiling cannot be below the default hold"
            )
        raw_accounting = env.get("HUB_CALL_ACCOUNTING", "").strip().lower()
        if raw_accounting not in _FLAG_VALUES:
            raise ConfigurationError(
                "HUB_CALL_ACCOUNTING must be 1/0, true/false, on/off or yes/no"
            )
        raw_jsonl = env.get("HUB_CALL_LOG_JSONL", "").strip()
        call_log_jsonl = None
        if raw_jsonl:
            call_log_jsonl = Path(raw_jsonl).expanduser()
            if not call_log_jsonl.is_absolute():
                raise ConfigurationError(
                    f"HUB_CALL_LOG_JSONL must be an absolute path, got {raw_jsonl!r}"
                )
            if not _FLAG_VALUES[raw_accounting]:
                raise ConfigurationError(
                    "HUB_CALL_LOG_JSONL requires HUB_CALL_ACCOUNTING=1; "
                    "the raw stream is written only while accounting is on"
                )
        detect_host_pauses = True
        if "HUB_DETECT_HOST_PAUSES" in env:
            raw_pause = env["HUB_DETECT_HOST_PAUSES"].strip().lower()
            if raw_pause:
                if raw_pause not in _FLAG_VALUES:
                    raise ConfigurationError(
                        "HUB_DETECT_HOST_PAUSES must be 1/0, true/false, on/off or yes/no"
                    )
                detect_host_pauses = _FLAG_VALUES[raw_pause]
        # A blank HUB_LOG_LEVEL means unset (an empty export), not an error;
        # anything else must name a standard level or startup fails (#652).
        log_level = log_level_from_env(env)
        raw_log_file = env.get("HUB_LOG_FILE", "").strip()
        if raw_log_file == "-":
            log_file = None
        elif raw_log_file:
            log_file = _path(raw_log_file, state_dir)
        else:
            log_file = default_log_file(state_dir)
        return cls(
            host=host,
            port=port,
            public_url=public_url,
            state_dir=state_dir,
            database_path=_path(env.get("HUB_DB_PATH", "hub.db"), state_dir),
            token=token,
            token_file=_path(env.get("HUB_TOKEN_FILE", "token"), state_dir),
            guides_dir=guides_dir,
            guides_source=guides_source,
            default_wait_s=default_wait_s,
            max_wait_s=max_wait_s,
            lost_after_s=_positive_seconds(env, "HUB_LOST_AFTER_S", DEFAULT_LOST_AFTER_S),
            sweep_interval_s=_positive_seconds(
                env, "HUB_SWEEP_INTERVAL_S", DEFAULT_SWEEP_INTERVAL_S
            ),
            event_lease_s=_positive_seconds(env, "HUB_EVENT_LEASE_S", DEFAULT_EVENT_LEASE_S),
            call_accounting=_FLAG_VALUES[raw_accounting],
            call_log_jsonl=call_log_jsonl,
            call_log_retain_runs=_positive_int(
                env, "HUB_CALL_LOG_RETAIN_RUNS", DEFAULT_CALL_LOG_RETAIN_RUNS
            ),
            call_log_retain_days=_positive_int(
                env, "HUB_CALL_LOG_RETAIN_DAYS", DEFAULT_CALL_LOG_RETAIN_DAYS
            ),
            operator_token_file=operator_token_path(env),
            detect_host_pauses=detect_host_pauses,
            log_level=log_level,
            log_file=log_file,
        )
