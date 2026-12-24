"""Version-controlled harness profiles and hold negotiation for the bridge and hub."""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from .config import ConfigurationError
from .constants import MAX_HOLD_DEFAULT_S, UNKNOWN
from .models import ModelSource

MAX_WAIT_S = 1800.0
WAIT_ADVERTISEMENT_HEADER = "X-Robomate-Wait-Advertisement"
HARNESS_MODE_HEADER = "X-Robomate-Harness-Mode"
HTTP_MARGIN_S = 15.0
CLIENT_TIMEOUT_S = 1900
FALLBACK_WAIT_S = float(MAX_HOLD_DEFAULT_S)
_MODE_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")


def valid_wait_mode(value: Any) -> bool:
    """Whether ``value`` is a launch-mode identifier from the shared vocabulary."""

    return isinstance(value, str) and _MODE_RE.fullmatch(value) is not None


def declared_harness_mode(env: Mapping[str, str]) -> str | None:
    """The launch mode a launcher exported, or None when it named none usable."""

    raw = env.get("HUB_HARNESS_MODE", "").strip()
    return raw if valid_wait_mode(raw) else None


@dataclass(frozen=True, slots=True)
class ClientTimeout:
    """Setting within the per-server entry, with timeout units per second.

    Most clients take one value at ``field``. OpenCode 2.x instead takes an
    object there, so ``subfields`` names the keys it writes and ``call_field``
    is the one that bounds a tool call.
    """

    field: str
    units_per_second: int
    default: int | None = None
    subfields: tuple[str, ...] = ()
    call_field: str | None = None

    def __post_init__(self) -> None:
        if not self.subfields:
            if self.call_field is not None:
                raise ValueError("call_field requires subfields")
        elif self.call_field not in self.subfields:
            raise ValueError("call_field must name one of subfields")

    @property
    def label(self) -> str:
        """The setting named in audit messages, for example ``timeout.execution``."""

        return self.field if self.call_field is None else f"{self.field}.{self.call_field}"


@dataclass(frozen=True, slots=True)
class HarnessProfile:
    supported_client_range: str
    max_hold_s: float
    user_config: str
    project_config: str | None
    timeout: ClientTimeout | None
    approval_controls: str
    bridge_grants: str
    agent_grants: str
    continuation: str
    limits: str


# Supported setup ranges include provisional settings. Certification requires
# separate evidence for an exact client version, mode, settings and grants.
_CLAUDE_INTERACTIVE = HarnessProfile(
    supported_client_range="2.x (measured on 2.1.325)",
    max_hold_s=FALLBACK_WAIT_S,
    user_config="~/.claude.json (respect CLAUDE_CONFIG_DIR)",
    project_config=".mcp.json",
    timeout=ClientTimeout("timeout", 1000),
    approval_controls="Named project-server approval and tool permissions",
    bridge_grants="Read its token and identity; connect to the hub",
    agent_grants="Sandbox denyRead where available; bridge runs outside that sandbox",
    continuation="Resume by session ID",
    limits="Calls background at 120 s with default settings",
)
_CODEX = HarnessProfile(
    supported_client_range="0.x (measured on 0.169.0)",
    max_hold_s=MAX_WAIT_S,
    user_config="${CODEX_HOME:-~/.codex}/config.toml",
    project_config="Trusted .codex/config.toml",
    timeout=ClientTimeout("tool_timeout_sec", 1, 300),
    approval_controls="Per-tool approval_mode for the server",
    bridge_grants="Read its token and identity; connect to the hub",
    agent_grants="Workspace-write and scoped tool approvals; path-specific read deny unverified",
    continuation="Resume by session ID",
    limits="Long calls on the execution tool path need the foreground polling instruction",
)
_OPENCODE = HarnessProfile(
    supported_client_range="2.4+ (measured on 2.4.2)",
    max_hold_s=MAX_WAIT_S,
    user_config=(
        "opencode.json[c] in the OpenCode XDG config directory, servers under mcp.servers"
    ),
    project_config="opencode.json[c], servers under mcp.servers",
    timeout=ClientTimeout(
        "timeout",
        1000,
        subfields=("startup", "catalog", "execution"),
        call_field="execution",
    ),
    approval_controls="Named MCP tool permissions",
    bridge_grants="Read its token and identity; connect to the hub",
    agent_grants=(
        "Headless token-directory denies via read and external_directory tool permissions; "
        "shell checks are best effort"
    ),
    continuation="Resume by session ID",
    limits="Long holds need the execution timeout and the bridge budget",
)
_ANTIGRAVITY = HarnessProfile(
    supported_client_range="1.x (measured on 1.5.9)",
    max_hold_s=MAX_WAIT_S,
    user_config="~/.gemini/config/mcp_config.json",
    project_config=".agents/mcp_config.json where supported",
    timeout=ClientTimeout("timeoutSeconds", 1, 180),
    approval_controls="Named server and tool approvals; enabledTools where required",
    bridge_grants="Read its token and identity; connect to the hub",
    agent_grants="Workspace trust and scoped tool approvals; no per-launch token-directory deny",
    continuation="Resume needs the recorded exact conversation ID",
    limits="Native Windows SSH support is unverified",
)
_DEVIN_CLI = HarnessProfile(
    supported_client_range="Provisional; holds measured on 3000.17.27 (Linux)",
    max_hold_s=FALLBACK_WAIT_S,
    user_config="$XDG_CONFIG_HOME/devin/mcp_config.json (default ~/.config/devin/mcp_config.json) "
    "or %APPDATA%/devin/mcp_config.json",
    project_config=".devin/mcp_config.json",
    timeout=None,
    approval_controls="Named-tool permission and workspace trust in the selected mode",
    bridge_grants="Read its token and identity; connect to the hub",
    agent_grants="No per-launch token-directory deny in the dangerous launcher mode",
    continuation="Resume needs the recorded exact conversation ID",
    limits="Silent calls of up to 1800 s returned; native Windows holds are unmeasured",
)
HARNESS_PROFILES: Mapping[tuple[str, str], HarnessProfile] = {
    ("claude-code", "interactive"): _CLAUDE_INTERACTIVE,
    ("claude-code", "print"): replace(
        _CLAUDE_INTERACTIVE,
        max_hold_s=1780.0,
        continuation="Print-mode supervisor and session resume",
        limits="Observed silent idle abort at 1800 s",
    ),
    ("codex", "interactive"): _CODEX,
    ("codex", "headless"): _CODEX,
    ("opencode", "interactive"): _OPENCODE,
    ("opencode", "headless"): _OPENCODE,
    ("antigravity", "interactive"): _ANTIGRAVITY,
    ("antigravity", "headless"): _ANTIGRAVITY,
    ("devin", "cli"): _DEVIN_CLI,
    ("devin", "local"): replace(
        _DEVIN_CLI,
        supported_client_range="Provisional; attempted on Desktop 3.18.2 (native Windows)",
        project_config=None,
        agent_grants="Effective sandbox and read boundary need verification",
        continuation="Unverified",
        limits="User entry only; holds over 100 s are unmeasured",
    ),
    ("cline", "ide"): HarnessProfile(
        supported_client_range="Provisional; attempted on 4.1.30 (native Windows)",
        max_hold_s=FALLBACK_WAIT_S,
        user_config="cline_mcp_settings.json on the extension host",
        project_config=None,
        timeout=None,
        approval_controls="Per-tool autoApprove on 3.x; one global MCP switch on 4.x",
        bridge_grants="Read its token and identity; connect to the hub",
        agent_grants="Effective sandbox and read boundary need verification",
        continuation="Unverified",
        limits="Ends the turn at the fifth identical call in a row; long holds unverified",
    ),
}
_DEFAULT_MODES = {
    "claude-code": "interactive",
    "codex": "interactive",
    "opencode": "interactive",
    "antigravity": "interactive",
    "devin": "cli",
    "cline": "ide",
}


def _budget(value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not (value > HTTP_MARGIN_S and value < math.inf)
    ):
        raise ValueError(f"client_budget_s must be finite and greater than {HTTP_MARGIN_S:g}")
    return float(value)


@dataclass(frozen=True, slots=True)
class WaitAdvertisement:
    mode: str
    client_budget_s: float

    @classmethod
    def from_wire(cls, value: Any) -> "WaitAdvertisement":
        if not isinstance(value, dict) or set(value) != {"mode", "client_budget_s"}:
            raise ValueError("wait_advertisement requires mode and client_budget_s")
        mode = value["mode"]
        if not valid_wait_mode(mode):
            raise ValueError("wait_advertisement mode must be a lowercase identifier")
        return cls(mode, _budget(value["client_budget_s"]))


@dataclass(frozen=True, slots=True)
class EffectiveWaitProfile:
    harness: str
    mode: str
    max_hold_s: float
    client_budget_s: float | None = None


def negotiate_wait(
    harness: str,
    harness_source: ModelSource,
    advertisement: WaitAdvertisement | None,
    hub_ceiling_s: float = MAX_WAIT_S,
) -> EffectiveWaitProfile:
    if advertisement is None:
        return EffectiveWaitProfile(harness, "fallback", min(FALLBACK_WAIT_S, hub_ceiling_s))
    mode = advertisement.mode
    profile = harness_profile(harness, mode)
    if profile is None or harness_source not in {ModelSource.ENV, ModelSource.INSTALL}:
        mode = "fallback"
    maximum = profile.max_hold_s if profile is not None and mode != "fallback" else FALLBACK_WAIT_S
    return EffectiveWaitProfile(
        harness,
        mode,
        min(maximum, advertisement.client_budget_s - HTTP_MARGIN_S, hub_ceiling_s),
        advertisement.client_budget_s,
    )


def wait_advertisement(harness: str, env: Mapping[str, str]) -> WaitAdvertisement | None:
    raw = env.get("HUB_MCP_TIMEOUT_S")
    if raw is None:
        return None
    mode = env.get("HUB_HARNESS_MODE", _DEFAULT_MODES.get(harness, "unknown"))
    try:
        return WaitAdvertisement.from_wire({"mode": mode, "client_budget_s": float(raw)})
    except ValueError as exc:
        raise ConfigurationError(f"HUB_MCP_TIMEOUT_S / HUB_HARNESS_MODE: {exc}") from exc


def harness_profile(harness: str, mode: str | None = None) -> HarnessProfile | None:
    selected_mode = _DEFAULT_MODES.get(harness, "") if mode is None else mode
    return HARNESS_PROFILES.get((harness, selected_mode))


def profile_wait_s(harness: str, mode: str | None = None) -> float:
    """Unknown modes and clients retain the measured safe short hold."""
    profile = harness_profile(harness, mode)
    return profile.max_hold_s if profile is not None else FALLBACK_WAIT_S


def bridge_wait_settings(
    harness: str, env: Mapping[str, str]
) -> tuple[WaitAdvertisement | None, float]:
    """Preserve the conservative bridge default when its budget cannot fit a full profile."""
    ad = wait_advertisement(harness, env)
    limit = negotiate_wait(harness, ModelSource.INSTALL, ad).max_hold_s
    default = min(FALLBACK_WAIT_S, limit)
    if ad is not None and limit == profile_wait_s(harness, ad.mode):
        default = limit
    raw = env.get("HUB_DEFAULT_WAIT_S")
    if raw is not None:
        try:
            value = float(raw)
        except ValueError as exc:
            raise ConfigurationError("HUB_DEFAULT_WAIT_S must be a number of seconds") from exc
        if not math.isfinite(value) or not 0 < value <= MAX_WAIT_S:
            raise ConfigurationError(
                f"HUB_DEFAULT_WAIT_S must be greater than zero and at most {MAX_WAIT_S:g}"
            )
        default = min(value, default)
    return ad, default


def default_wait_s(harness: str, env: Mapping[str, str]) -> float:
    return bridge_wait_settings(harness, env)[1]


@dataclass(frozen=True, slots=True)
class WaitProfileShortfall:
    """A launched agent's negotiated hold is below its harness profile (#775).

    ``intended_mode`` is the mode the profile is judged against: the launch mode
    for a fallback, else the negotiated mode. ``launch_mode`` is that declared
    mode, or ``unknown`` when the mode was known but the launch was not.
    ``fallback`` says which of the two causes it was, and ``profile_s`` is the
    full hold for that mode.
    """

    harness: str
    launch_mode: str
    intended_mode: str
    hold_s: float
    profile_s: float
    fallback: bool

    @property
    def reason(self) -> str:
        """A stable label for a durable record: ``fallback`` or ``below-profile``."""

        return "fallback" if self.fallback else "below-profile"


@dataclass(frozen=True, slots=True)
class WaitProfileAssessment:
    """What a negotiated profile alone can say (#775, #852).

    ``shortfall`` is set when the hold is below its harness profile.
    ``unjudged_fallback_s`` is the negotiated hold when the mode is the fallback
    and no launch mode was declared: a manual bridge, or a rejoin after a
    restart that did not re-advertise its mode. That case cannot be compared
    with a profile, so ``robomate status`` reports it without a warning.
    """

    shortfall: WaitProfileShortfall | None = None
    unjudged_fallback_s: float | None = None


def assess_wait_profile(profile: Mapping[str, Any]) -> WaitProfileAssessment:
    """Judge a negotiated hold against its harness profile (#775).

    A fallback is judged only when the bridge declared the mode its launch used;
    without it the join may be a manual bridge, whose short hold says nothing
    about the profile (#852). A known negotiated mode is compared directly, so a
    short advertisement or hub ceiling is visible wherever the report is read.
    """

    harness = profile.get("harness")
    mode = profile.get("mode")
    hold = profile.get("max_hold_s")
    launch_mode = profile.get("launch_mode")
    if not isinstance(harness, str) or not harness:
        return WaitProfileAssessment()
    if not isinstance(mode, str) or not mode:
        return WaitProfileAssessment()
    if isinstance(hold, bool) or not isinstance(hold, int | float):
        return WaitProfileAssessment()
    try:
        hold_s = float(hold)
    except OverflowError:
        return WaitProfileAssessment()
    if not math.isfinite(hold_s):
        return WaitProfileAssessment()
    declared = (
        launch_mode
        if isinstance(launch_mode, str) and launch_mode != UNKNOWN and valid_wait_mode(launch_mode)
        else None
    )
    if mode == "fallback":
        if declared is None:
            return WaitProfileAssessment(unjudged_fallback_s=hold_s)
        intended = declared
    else:
        intended = mode
    if intended == "headless" and harness == "claude-code":
        intended = "print"
    full = profile_wait_s(harness, intended)
    if hold_s >= full:
        return WaitProfileAssessment()
    return WaitProfileAssessment(
        shortfall=WaitProfileShortfall(
            harness, declared or UNKNOWN, intended, hold_s, full, mode == "fallback"
        )
    )


def wait_profile_record(
    profile: Mapping[str, Any] | None, *, launch_mode: str | None
) -> dict[str, Any]:
    """The durable join record of a negotiated profile (#852).

    It always names all four negotiated fields so a post-run review can find a
    join that could not report its launch mode. ``launch_mode`` is the literal
    ``unknown`` when the bridge declared none: a manual bridge, or a launched
    one that reconnected without re-advertising its mode. ``degraded`` is the
    ``robomate status`` warning condition, judged by the same helper, so the
    durable record and the live warning cannot disagree.
    """

    effective = dict(profile) if isinstance(profile, Mapping) else {}
    raw_mode = effective.get("mode")
    mode = raw_mode if isinstance(raw_mode, str) and raw_mode else UNKNOWN
    max_hold_s = _record_seconds(effective.get("max_hold_s"))
    client_budget_s = _record_seconds(effective.get("client_budget_s"))
    declared = launch_mode if valid_wait_mode(launch_mode) else UNKNOWN
    shortfall = assess_wait_profile(effective | {"launch_mode": declared}).shortfall
    return {
        "launch_mode": declared,
        "mode": mode,
        "max_hold_s": max_hold_s,
        "client_budget_s": client_budget_s,
        "degraded": shortfall is not None,
        "degraded_reason": None if shortfall is None else shortfall.reason,
    }


def _record_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) else None
