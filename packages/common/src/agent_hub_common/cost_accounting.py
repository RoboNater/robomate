"""Model pricing matrix, corporate credit rates, and prompt caching multipliers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from collections.abc import Mapping


@dataclass(frozen=True, slots=True)
class ModelRates:
    """Pricing rates in corporate credits per 1,000,000 tokens."""

    model_pattern: str
    input_per_m: float = 2.50
    output_per_m: float = 10.00
    reasoning_per_m: float = 10.00
    cache_read_per_m: float = 0.25   # Typically 90% discount over input
    cache_write_per_m: float = 3.125 # Typically 1.25x input rate


# Standard corporate catalog pricing
DEFAULT_MODEL_RATES: list[ModelRates] = [
    # OpenAI GPT-5 family (Codex)
    ModelRates(
        model_pattern=r"^(gpt-5|gpt-5\.6|o1|o3).*",
        input_per_m=3.00,
        output_per_m=12.00,
        reasoning_per_m=12.00,
        cache_read_per_m=0.30,
        cache_write_per_m=3.75,
    ),
    # Anthropic Claude 3.7 Sonnet family
    ModelRates(
        model_pattern=r"^(claude-3-7-sonnet|claude-3\.7|sonnet-3\.7).*",
        input_per_m=3.00,
        output_per_m=15.00,
        reasoning_per_m=15.00,
        cache_read_per_m=0.30,
        cache_write_per_m=3.75,
    ),
    # Anthropic Claude 3.5 Haiku
    ModelRates(
        model_pattern=r"^(claude-3-5-haiku|haiku).*",
        input_per_m=0.80,
        output_per_m=4.00,
        reasoning_per_m=4.00,
        cache_read_per_m=0.08,
        cache_write_per_m=1.00,
    ),
    # Fallback default
    ModelRates(
        model_pattern=r".*",
        input_per_m=2.00,
        output_per_m=8.00,
        reasoning_per_m=8.00,
        cache_read_per_m=0.20,
        cache_write_per_m=2.50,
    ),
]


def resolve_rates(
    model_name: str | None,
    custom_rates: list[ModelRates] | None = None,
) -> ModelRates:
    """Find the matching pricing rates for a given model string."""
    catalog = custom_rates or DEFAULT_MODEL_RATES
    name = (model_name or "").lower().strip()
    for rate in catalog:
        if re.search(rate.model_pattern, name, re.IGNORECASE):
            return rate
    return catalog[-1]


def compute_credits(
    input_tokens: int = 0,
    output_tokens: int = 0,
    reasoning_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    model_name: str | None = None,
    rates: ModelRates | None = None,
) -> float:
    """Calculate corporate credits consumed, discounting cached tokens properly."""
    resolved = rates or resolve_rates(model_name)
    cost = (
        (input_tokens * resolved.input_per_m)
        + (output_tokens * resolved.output_per_m)
        + (reasoning_tokens * resolved.reasoning_per_m)
        + (cache_read_tokens * resolved.cache_read_per_m)
        + (cache_write_tokens * resolved.cache_write_per_m)
    ) / 1_000_000.0
    return round(cost, 6)


@dataclass(slots=True)
class QuotaConfig:
    """Corporate allocation boundaries and circuit breaker thresholds."""

    daily_credit_limit: float = 250.0
    weekly_credit_limit: float = 1200.0
    consecutive_failure_limit: int = 3
    budget_circuit_breaker_ratio: float = 1.5  # 150% of task estimate
