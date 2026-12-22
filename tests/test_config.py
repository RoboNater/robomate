import logging
import socket
import sys
from pathlib import Path

import pytest
from agent_hub_common import (
    UNKNOWN,
    AgentProfile,
    ConfigurationError,
    HubSettings,
    ModelSource,
    config,
    profile_from_env,
)
from agent_hub_common.logging_setup import (
    clear_hub_logging,
    default_log_file,
    setup_hub_logging,
    uvicorn_log_config,
)


def test_settings_have_local_defaults(tmp_path: Path) -> None:
    settings = HubSettings.from_env({"XDG_STATE_HOME": str(tmp_path)})

    assert settings.host == "127.0.0.1"
    assert settings.port == 8420
    assert settings.public_url == "http://127.0.0.1:8420"
    assert settings.state_dir == tmp_path / "agent-hub"
    assert settings.database_path == tmp_path / "agent-hub/hub.db"
    assert settings.token_file == tmp_path / "agent-hub/token"
    # Guides are checkout content, not state: the default is the repository's
    # own top-level guides/ directory (§6).
    assert settings.guides_dir == Path(__file__).resolve().parents[1] / "guides"
    assert settings.guides_source == "editable"
    assert settings.event_lease_s == 600.0


def test_state_paths_ignore_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {"XDG_STATE_HOME": "relative-state"}
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()

    monkeypatch.chdir(tmp_path / "one")
    first = HubSettings.from_env(env)
    monkeypatch.chdir(tmp_path / "two")
    second = HubSettings.from_env(env)

    assert first.state_dir == second.state_dir
    assert first.database_path == second.database_path
    assert first.token_file == second.token_file
    assert first.guides_dir == second.guides_dir


def test_relative_xdg_state_home_falls_back_to_the_default() -> None:
    # The XDG base-directory specification declares a relative value invalid.
    settings = HubSettings.from_env({"XDG_STATE_HOME": "relative-state"})

    assert settings.state_dir == Path.home() / ".local/state/agent-hub"


def test_relative_state_dir_is_rejected() -> None:
    with pytest.raises(ConfigurationError, match="absolute"):
        HubSettings.from_env({"HUB_STATE_DIR": "state"})


def test_relative_guides_dir_is_rejected() -> None:
    with pytest.raises(ConfigurationError, match="absolute"):
        HubSettings.from_env({"HUB_GUIDES_DIR": "guides"})


def test_the_guides_directory_is_configurable(tmp_path: Path) -> None:
    settings = HubSettings.from_env({"HUB_GUIDES_DIR": str(tmp_path / "elsewhere/guides")})

    assert settings.guides_dir == tmp_path / "elsewhere/guides"
    assert settings.guides_source == "HUB_GUIDES_DIR"


def test_relative_state_paths_resolve_against_the_state_directory(tmp_path: Path) -> None:
    settings = HubSettings.from_env(
        {
            "HUB_STATE_DIR": str(tmp_path / "state"),
            "HUB_DB_PATH": "state.sqlite",
            "HUB_TOKEN_FILE": "secrets/token",
        }
    )

    assert settings.database_path == tmp_path / "state/state.sqlite"
    assert settings.token_file == tmp_path / "state/secrets/token"


def test_default_state_dir_falls_back_to_the_home_directory() -> None:
    settings = HubSettings.from_env({})

    assert settings.state_dir == Path.home() / ".local/state/agent-hub"


@pytest.mark.parametrize("port", ["zero", "0", "65536"])
def test_settings_reject_invalid_ports(port: str) -> None:
    with pytest.raises(ConfigurationError):
        HubSettings.from_env({"HUB_PORT": port})


def test_settings_normalize_overrides(tmp_path: Path) -> None:
    settings = HubSettings.from_env(
        {
            "HUB_HOST": "0.0.0.0",
            "HUB_PORT": "9000",
            "HUB_PUBLIC_URL": "https://hub.example/",
            "HUB_STATE_DIR": str(tmp_path),
            "HUB_DB_PATH": "state.sqlite",
            "HUB_TOKEN": " secret ",
            "HUB_TOKEN_FILE": "unused-token",
        }
    )

    assert settings.host == "0.0.0.0"
    assert settings.port == 9000
    assert settings.public_url == "https://hub.example"
    assert settings.database_path == tmp_path / "state.sqlite"
    assert settings.token == "secret"


@pytest.mark.parametrize(
    "host",
    ["0.0.0.0", "::", "[::]", "0:0:0:0:0:0:0:0", "[0000:0000:0000:0000:0000:0000:0000:0000]", "*"],
)
def test_wildcard_bind_requires_an_explicit_public_url(host: str) -> None:
    with pytest.raises(ConfigurationError, match="HUB_PUBLIC_URL"):
        HubSettings.from_env({"HUB_HOST": host})


def test_wildcard_bind_accepts_an_explicit_public_url() -> None:
    settings = HubSettings.from_env(
        {"HUB_HOST": "0.0.0.0", "HUB_PUBLIC_URL": "http://alice-host:8420"}
    )

    assert settings.public_url == "http://alice-host:8420"


@pytest.mark.parametrize("host", ["::1", "[::1]", "0:0:0:0:0:0:0:1"])
def test_ipv6_bind_host_is_normalized_for_the_socket_and_the_url(host: str) -> None:
    settings = HubSettings.from_env({"HUB_HOST": host})

    # The resolver rejects the bracketed form, so brackets belong only in the URL.
    assert settings.host == "::1"
    assert settings.public_url == "http://[::1]:8420"
    assert socket.getaddrinfo(settings.host, settings.port, type=socket.SOCK_STREAM)


def test_hostnames_are_left_alone() -> None:
    settings = HubSettings.from_env({"HUB_HOST": "alice-host"})

    assert settings.host == "alice-host"
    assert settings.public_url == "http://alice-host:8420"


@pytest.mark.parametrize(
    ("name", "value"),
    [("HUB_PUBLIC_URL", "ftp://hub.example"), ("HUB_TOKEN", "   ")],
)
def test_settings_reject_invalid_overrides(name: str, value: str) -> None:
    with pytest.raises(ConfigurationError):
        HubSettings.from_env({name: value})


def test_wait_bounds_and_timer_liveness_have_independent_defaults() -> None:
    settings = HubSettings.from_env({})

    assert settings.default_wait_s == 120
    assert settings.max_wait_s == 1800
    assert settings.lost_after_s == 180
    assert settings.sweep_interval_s == 10


def test_lowering_the_default_hold_does_not_change_timer_liveness() -> None:
    settings = HubSettings.from_env({"HUB_DEFAULT_WAIT_S": "20"})

    assert settings.max_wait_s == 1800
    assert settings.lost_after_s == 180


def test_a_requested_wait_is_clamped_to_the_ceiling() -> None:
    settings = HubSettings.from_env({"HUB_DEFAULT_WAIT_S": "30", "HUB_MAX_WAIT_S": "45"})

    assert settings.bounded_wait(None) == 30
    assert settings.bounded_wait(10) == 10
    assert settings.bounded_wait(9000) == 45
    assert settings.bounded_wait(-5) == 0


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({"HUB_DEFAULT_WAIT_S": "0"}, id="zero-wait"),
        pytest.param({"HUB_SWEEP_INTERVAL_S": "-1"}, id="negative-interval"),
        pytest.param({"HUB_MAX_WAIT_S": "soon"}, id="not-a-number"),
        pytest.param(
            {"HUB_DEFAULT_WAIT_S": "120", "HUB_MAX_WAIT_S": "60"}, id="ceiling-below-default"
        ),
        pytest.param({"HUB_LOST_AFTER_S": "0"}, id="zero-lost-after"),
    ],
)
def test_settings_reject_inconsistent_timings(env: dict[str, str]) -> None:
    with pytest.raises(ConfigurationError):
        HubSettings.from_env(env)


def test_guides_fall_back_to_the_state_directory_outside_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Installed as a plain wheel there is no workspace above the package, and
    # the ancestor that would hold guides/ belongs to someone else.
    installed = tmp_path / "site-packages/a/b/c/agent_hub_common/config.py"
    installed.parent.mkdir(parents=True)
    monkeypatch.setattr(config, "__file__", str(installed))

    settings = HubSettings.from_env({"HUB_STATE_DIR": str(tmp_path / "state")})

    assert settings.guides_dir == tmp_path / "state/guides"
    assert settings.guides_source == "state"


def test_profile_reads_the_launcher_environment() -> None:
    profile = profile_from_env(
        {
            "HUB_HARNESS": " claude-code ",
            "HUB_HARNESS_VERSION": "2.1.268",
            "HUB_PROVIDER": "anthropic",
            "HUB_MODEL": "claude-opus-5",
            "HUB_EFFORT": " high ",
            "HUB_CAPABILITIES": "python,gh, python ,",
        }
    )

    assert profile == AgentProfile(
        harness="claude-code",
        harness_source=ModelSource.ENV,
        harness_version="2.1.268",
        provider="anthropic",
        model="claude-opus-5",
        model_source=ModelSource.ENV,
        effort="high",
        effort_source=ModelSource.ENV,
        capabilities=("python", "gh"),
    )


@pytest.mark.parametrize(
    "env", [{}, {"HUB_HARNESS": " ", "HUB_MODEL": "", "HUB_CAPABILITIES": ","}]
)
def test_profile_fields_left_unset_are_unknown(env: dict[str, str]) -> None:
    profile = profile_from_env(env)

    assert profile == AgentProfile()
    assert (profile.harness, profile.harness_version, profile.provider, profile.model) == (
        UNKNOWN,
        UNKNOWN,
        UNKNOWN,
        UNKNOWN,
    )
    assert profile.model_source is ModelSource.UNKNOWN
    assert profile.capabilities == ()


def test_profile_accepts_the_step_4_runtime_name_for_the_harness() -> None:
    assert profile_from_env({"AGENT_RUNTIME": "codex"}).harness == "codex"
    assert profile_from_env({"AGENT_RUNTIME": "codex", "HUB_HARNESS": "gemini"}).harness == "gemini"


def test_a_model_named_unknown_has_no_source() -> None:
    assert profile_from_env({"HUB_MODEL": UNKNOWN}).model_source is ModelSource.UNKNOWN


def test_custom_event_lease_seconds(tmp_path: Path) -> None:
    settings = HubSettings.from_env(
        {
            "XDG_STATE_HOME": str(tmp_path),
            "HUB_EVENT_LEASE_S": "300",
        }
    )
    assert settings.event_lease_s == 300.0


def test_call_accounting_is_off_unless_enabled(tmp_path: Path) -> None:
    base = {"HUB_STATE_DIR": str(tmp_path)}
    assert HubSettings.from_env(base).call_accounting is False
    assert HubSettings.from_env(base).call_log_jsonl is None
    for value in ("1", "true", "ON", " yes "):
        assert HubSettings.from_env({**base, "HUB_CALL_ACCOUNTING": value}).call_accounting
    for value in ("0", "false", "off", "no", ""):
        assert not HubSettings.from_env({**base, "HUB_CALL_ACCOUNTING": value}).call_accounting

    jsonl = tmp_path / "calls.jsonl"
    enabled = HubSettings.from_env(
        {**base, "HUB_CALL_ACCOUNTING": "1", "HUB_CALL_LOG_JSONL": str(jsonl)}
    )
    assert enabled.call_log_jsonl == jsonl


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"HUB_CALL_ACCOUNTING": "maybe"}, "HUB_CALL_ACCOUNTING must be"),
        (
            {"HUB_CALL_ACCOUNTING": "1", "HUB_CALL_LOG_JSONL": "calls.jsonl"},
            "HUB_CALL_LOG_JSONL must be an absolute path",
        ),
        # absolute() adds the drive a Windows absolute path needs.
        (
            {"HUB_CALL_LOG_JSONL": str(Path("/abs/calls.jsonl").absolute())},
            "requires HUB_CALL_ACCOUNTING=1",
        ),
    ],
)
def test_call_accounting_settings_are_validated(
    tmp_path: Path, env: dict[str, str], message: str
) -> None:
    with pytest.raises(ConfigurationError, match=message):
        HubSettings.from_env({"HUB_STATE_DIR": str(tmp_path), **env})


def test_call_log_retention_defaults_and_overrides(tmp_path: Path) -> None:
    base = {"HUB_STATE_DIR": str(tmp_path)}
    defaults = HubSettings.from_env(base)
    assert defaults.call_log_retain_runs == 20
    assert defaults.call_log_retain_days == 30

    custom = HubSettings.from_env(
        {
            **base,
            "HUB_CALL_LOG_RETAIN_RUNS": " 5 ",
            "HUB_CALL_LOG_RETAIN_DAYS": "7",
        }
    )
    assert custom.call_log_retain_runs == 5
    assert custom.call_log_retain_days == 7


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"HUB_CALL_LOG_RETAIN_RUNS": "0"}, "HUB_CALL_LOG_RETAIN_RUNS must be a positive integer"),
        (
            {"HUB_CALL_LOG_RETAIN_RUNS": "-2"},
            "HUB_CALL_LOG_RETAIN_RUNS must be a positive integer",
        ),
        (
            {"HUB_CALL_LOG_RETAIN_RUNS": "1.5"},
            "HUB_CALL_LOG_RETAIN_RUNS must be a positive integer",
        ),
        (
            {"HUB_CALL_LOG_RETAIN_RUNS": "many"},
            "HUB_CALL_LOG_RETAIN_RUNS must be a positive integer",
        ),
        (
            {"HUB_CALL_LOG_RETAIN_RUNS": ""},
            "HUB_CALL_LOG_RETAIN_RUNS must be a positive integer",
        ),
        ({"HUB_CALL_LOG_RETAIN_DAYS": "0"}, "HUB_CALL_LOG_RETAIN_DAYS must be a positive integer"),
        (
            {"HUB_CALL_LOG_RETAIN_DAYS": "-1"},
            "HUB_CALL_LOG_RETAIN_DAYS must be a positive integer",
        ),
        (
            {"HUB_CALL_LOG_RETAIN_DAYS": "30d"},
            "HUB_CALL_LOG_RETAIN_DAYS must be a positive integer",
        ),
    ],
)
def test_call_log_retention_rejects_non_positive_integers(
    tmp_path: Path, env: dict[str, str], message: str
) -> None:
    with pytest.raises(ConfigurationError, match=message):
        HubSettings.from_env({"HUB_STATE_DIR": str(tmp_path), **env})


def test_detect_host_pauses_defaults_to_true_and_respects_env(tmp_path: Path) -> None:
    base = {"HUB_STATE_DIR": str(tmp_path)}
    assert HubSettings.from_env(base).detect_host_pauses is True
    var = "HUB_DETECT_HOST_PAUSES"
    for value in ("1", "true", "ON", "yes"):
        assert HubSettings.from_env({**base, var: value}).detect_host_pauses is True
    for value in ("0", "false", "off", "no"):
        assert HubSettings.from_env({**base, var: value}).detect_host_pauses is False
    assert HubSettings.from_env({**base, var: ""}).detect_host_pauses is True
    with pytest.raises(ConfigurationError, match=f"{var} must be"):
        HubSettings.from_env({**base, var: "invalid"})


# Hub logging (#652): level parsing, HUB_LOG_FILE handling and the shared setup.


def test_log_level_defaults_to_info_and_accepts_the_standard_names() -> None:
    assert HubSettings.from_env({}).log_level == "INFO"
    # A blank export means unset, not an invalid value.
    assert HubSettings.from_env({"HUB_LOG_LEVEL": ""}).log_level == "INFO"
    for value in ("DEBUG", "debug", " Warning ", "eRROR", "critical"):
        settings = HubSettings.from_env({"HUB_LOG_LEVEL": value})
        assert settings.log_level == value.strip().upper()


@pytest.mark.parametrize("value", ["verbose", "INFO2", "NOTICE", "INF O", "trace"])
def test_an_invalid_log_level_refuses_startup(value: str) -> None:
    with pytest.raises(ConfigurationError, match="HUB_LOG_LEVEL must be one of"):
        HubSettings.from_env({"HUB_LOG_LEVEL": value})


def test_hub_log_file_defaults_is_disables_and_resolves(tmp_path: Path) -> None:
    state = tmp_path / "state"
    base = {"HUB_STATE_DIR": str(state)}

    assert HubSettings.from_env(base).log_file == default_log_file(state)
    assert HubSettings.from_env({**base, "HUB_LOG_FILE": "-"}).log_file is None
    custom = tmp_path / "elsewhere/hub.log"
    assert HubSettings.from_env({**base, "HUB_LOG_FILE": str(custom)}).log_file == custom
    # Relative values resolve against the state directory like HUB_DB_PATH.
    relative = HubSettings.from_env({**base, "HUB_LOG_FILE": "logs/custom.log"})
    assert relative.log_file == state / "logs/custom.log"


def test_the_shared_setup_applies_the_level_to_root_and_uvicorn(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "hub.log"

    def ours() -> list[logging.Handler]:
        return [
            handler
            for handler in logging.getLogger().handlers
            if getattr(handler, "_robomate_hub_log_handler", False)
        ]

    try:
        setup_hub_logging("DEBUG", log_file)
        root = logging.getLogger()

        assert root.level == logging.DEBUG
        # The stderr handler and the file handler, both added by the setup;
        # only this setup's own handlers are counted, so a handler another
        # in-process entry-point test left behind cannot mask a missing one.
        assert len(ours()) == 2
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            assert logging.getLogger(name).level == logging.DEBUG

        assert log_file.is_file()
        if sys.platform != "win32":
            assert log_file.stat().st_mode & 0o777 == 0o600
            assert log_file.parent.stat().st_mode & 0o777 == 0o700
        logging.getLogger("test.logging_setup").debug("level reaches the file")
        assert "level reaches the file" in log_file.read_text(encoding="utf-8")
        # One newline translation only: without O_BINARY the CRT would turn
        # every line ending into \r\r\n on native Windows (#652 r1-1), which
        # the required windows CI job exercises.
        raw = log_file.read_bytes()
        assert b"\r\r\n" not in raw
        if sys.platform == "win32":
            assert b"\r\n" in raw

        # A second call replaces the handlers instead of stacking them.
        setup_hub_logging("WARNING", None)
        assert len(ours()) == 1
        assert logging.getLogger().level == logging.WARNING
    finally:
        clear_hub_logging()


def test_the_shared_setup_can_disable_the_file() -> None:
    try:
        setup_hub_logging("INFO", None)
        logging.getLogger("test.logging_setup").info("stderr only")
        ours = [
            handler
            for handler in logging.getLogger().handlers
            if getattr(handler, "_robomate_hub_log_handler", False)
        ]
        assert len(ours) == 1
        assert not isinstance(ours[0], logging.handlers.RotatingFileHandler)
    finally:
        clear_hub_logging()


def test_uvicorn_log_config_carries_the_level_without_handlers_of_its_own() -> None:
    settings = uvicorn_log_config("WARNING")

    assert settings["version"] == 1
    # The application's loggers must survive uvicorn's reconfiguration.
    assert settings["disable_existing_loggers"] is False
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        assert settings["loggers"][name] == {"level": "WARNING", "propagate": True}
    assert "handlers" not in settings


def test_setup_hub_logging_uses_agent_dir_mode_and_preserves_windows_acls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1064: state/logs/ uses agent_dir_mode() so Codex post-run can read hub.log on Windows."""

    from agent_hub_common import logging_setup
    from windows_acl import assert_windows_dacl_inherits

    calls: list[tuple[Path, int]] = []
    original_mkdir = Path.mkdir

    def record_mkdir(
        path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False
    ) -> None:
        calls.append((path, mode))
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    probed_log = tmp_path / "probed" / "logs" / "hub.log"
    try:
        with monkeypatch.context() as patch:
            patch.setattr(logging_setup, "agent_dir_mode", lambda: 0o755)
            patch.setattr(Path, "mkdir", record_mkdir)
            setup_hub_logging("INFO", probed_log)
        assert (probed_log.parent, 0o755) in calls

        real_log = tmp_path / "real" / "logs" / "hub.log"
        setup_hub_logging("INFO", real_log)
        logging.getLogger("test.logging_setup").info("acl check")
        if sys.platform == "win32":
            assert_windows_dacl_inherits(real_log.parent)
            assert_windows_dacl_inherits(real_log)
        else:
            assert real_log.parent.stat().st_mode & 0o777 == 0o700
            assert real_log.stat().st_mode & 0o777 == 0o600
    finally:
        clear_hub_logging()
