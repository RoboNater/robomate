"""Harness wait profiles and the per-server timeout each one describes."""

import pytest
from agent_hub_common.waits import ClientTimeout, harness_profile


def test_opencode_profile_describes_the_2x_client() -> None:
    profile = harness_profile("opencode", "headless")
    assert profile is not None
    assert profile.supported_client_range == "2.4+ (measured on 2.4.2)"
    assert profile.timeout == ClientTimeout(
        "timeout",
        1000,
        subfields=("startup", "catalog", "execution"),
        call_field="execution",
    )
    assert "mcp.servers" in profile.user_config
    assert profile.project_config is not None
    assert "mcp.servers" in profile.project_config


def test_object_timeout_names_the_call_subfield() -> None:
    timeout = ClientTimeout(
        "timeout",
        1000,
        subfields=("startup", "catalog", "execution"),
        call_field="execution",
    )
    assert timeout.label == "timeout.execution"
    assert ClientTimeout("tool_timeout_sec", 1, 300).label == "tool_timeout_sec"


@pytest.mark.parametrize(
    ("subfields", "call_field"),
    [((), "execution"), (("execution",), "startup")],
)
def test_object_timeout_rejects_an_unknown_call_field(
    subfields: tuple[str, ...], call_field: str
) -> None:
    with pytest.raises(ValueError, match="call_field"):
        ClientTimeout("timeout", 1000, subfields=subfields, call_field=call_field)
