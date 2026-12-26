"""Model pricing matrix, corporate credit rates, and prompt caching multipliers."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ModelRates:
    """Pricing rates in corporate credits per 1,000,000 tokens."""

    model_pattern: str
    input_per_m: float = 2.50
    output_per_m: float = 10.00
    reasoning_per_m: float = 10.00
    cache_read_per_m: float = 0.25  # Typically 90% discount over input
    cache_write_per_m: float = 3.125  # Typically 1.25x input rate


# Standard corporate catalog pricing
DEFAULT_MODEL_RATES: list[ModelRates] = [
    # Amazon Ergo / AIF Ergo (Ultra-cheap internal model, optimal for Alice/orchestrator)
    ModelRates(
        model_pattern=r"^(ergo|amazon-ergo|aif-ergo|amazon\.ergo).*",
        input_per_m=0.15,
        output_per_m=0.60,
        reasoning_per_m=0.60,
        cache_read_per_m=0.015,
        cache_write_per_m=0.1875,
    ),
    # OpenCode Genesis family (Cost-effective medium tier for Bob / implementer)
    ModelRates(
        model_pattern=r"^(genesis|genesis-?11|opencode-go/genesis|opencode/genesis).*",
        input_per_m=0.50,
        output_per_m=2.00,
        reasoning_per_m=2.00,
        cache_read_per_m=0.05,
        cache_write_per_m=0.625,
    ),
    # GLM & Muse open/internal models
    ModelRates(
        model_pattern=r"^(glm|muse|opencode-go/(glm|muse)).*",
        input_per_m=0.40,
        output_per_m=1.60,
        reasoning_per_m=1.60,
        cache_read_per_m=0.04,
        cache_write_per_m=0.50,
    ),
    # Anthropic Claude Opus family (High-cost frontier model: Opus 3, Opus 4.6)
    ModelRates(
        model_pattern=r"^(claude-3-opus|claude-opus|opus).*",
        input_per_m=15.00,
        output_per_m=75.00,
        reasoning_per_m=75.00,
        cache_read_per_m=1.50,
        cache_write_per_m=18.75,
    ),
    # Anthropic Claude 3.7 / 3.5 Sonnet family
    ModelRates(
        model_pattern=r"^(claude-3-7-sonnet|claude-3-5-sonnet|claude-3\.[57]|sonnet).*",
        input_per_m=3.00,
        output_per_m=15.00,
        reasoning_per_m=15.00,
        cache_read_per_m=0.30,
        cache_write_per_m=3.75,
    ),
    # Anthropic Claude 3.5 Haiku
    ModelRates(
        model_pattern=r"^(claude-3-5-haiku|claude-haiku|haiku).*",
        input_per_m=0.80,
        output_per_m=4.00,
        reasoning_per_m=4.00,
        cache_read_per_m=0.08,
        cache_write_per_m=1.00,
    ),
    # OpenAI GPT-5 family (Codex, GPT-5.6, o1, o3)
    ModelRates(
        model_pattern=r"^(gpt-5|gpt-5\.6|o1|o3|codex).*",
        input_per_m=3.00,
        output_per_m=12.00,
        reasoning_per_m=12.00,
        cache_read_per_m=0.30,
        cache_write_per_m=3.75,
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


class ModelTier(StrEnum):
    """Categorized model capacity and cost tiers."""

    TINY = "tiny"
    SMALL = "small"
    MEDIUM = "medium"
    LARGE = "large"


def classify_model_tier(model_name: str | None) -> ModelTier:
    """Classify a model into a capacity and cost tier."""
    name = (model_name or "").lower().strip()
    if re.search(r"^(ergo|amazon-ergo|aif-ergo|amazon\.ergo)", name):
        return ModelTier.TINY
    if re.search(r"^(claude-3-5-haiku|claude-haiku|haiku|glm|muse)", name):
        return ModelTier.SMALL
    if re.search(r"^(genesis|genesis-?11|opencode/genesis|claude-3-5-sonnet)", name):
        return ModelTier.MEDIUM
    if re.search(r"^(claude-3-opus|claude-opus|opus|gpt-5|gpt-5\.6|o1|o3|claude-3-7-sonnet)", name):
        return ModelTier.LARGE
    return ModelTier.MEDIUM


def evaluate_model_fit(
    role: str,
    model_name: str | None,
    task_size: str = "medium",
) -> dict[str, Any]:
    """Evaluate appropriateness of a chosen model for a role and task size.

    Generates proactive cost warnings and suggestions before running an expensive model.
    """
    clean_role = (role or "").lower().strip()
    tier = classify_model_tier(model_name)
    model_label = model_name or "default model"

    # Estimated tokens per task complexity
    estimates: dict[str, tuple[int, int, int]] = {
        "small": (15_000, 3_000, 25_000),
        "medium": (60_000, 15_000, 150_000),
        "large": (200_000, 45_000, 600_000),
    }
    in_tok, out_tok, cache_tok = estimates.get(task_size.lower(), estimates["medium"])

    # Reviewers typically consume ~20-30% of total implementation volume
    if clean_role in ("charlie", "reviewer"):
        in_tok = in_tok // 3
        out_tok = out_tok // 4
        cache_tok = cache_tok // 2
    elif clean_role in ("alice", "orchestrator"):
        in_tok = in_tok // 5
        out_tok = max(1_000, out_tok // 8)
        cache_tok = cache_tok // 4

    est_credits = compute_credits(
        input_tokens=in_tok,
        output_tokens=out_tok,
        cache_read_tokens=cache_tok,
        model_name=model_name,
    )

    warning: str | None = None
    recommendation: str = "Model choice is well-balanced for this role and task."

    if clean_role in ("alice", "orchestrator"):
        if tier in (ModelTier.LARGE, ModelTier.MEDIUM):
            warning = (
                f"Alice only coordinates workflow transitions. Using '{model_label}' "
                f"is cost-heavy for pure orchestration without coding advantage."
            )
            recommendation = (
                "Switch Alice to Amazon Ergo or Claude Haiku for maximum cost efficiency."
            )
        else:
            recommendation = "Amazon Ergo or Haiku is optimal for Alice orchestration."

    elif clean_role in ("charlie", "reviewer"):
        if tier in (ModelTier.TINY, ModelTier.SMALL):
            warning = (
                f"Charlie reviews code for subtle bugs, security vulnerabilities, and regressions. "
                f"Smaller models ({model_label}) have high risk of rubber-stamping approvals."
            )
            recommendation = (
                "Upgrade Charlie to Claude 3.7 Sonnet or Claude Opus; review token volume is small "
                "so the credit impact is low, but defect detection quality is paramount."
            )
        else:
            recommendation = "High-reasoning frontier models provide optimal review quality."

    elif clean_role in ("bob", "implementer"):
        if tier == ModelTier.LARGE and task_size.lower() != "large":
            warning = (
                f"Bob is set to high-cost '{model_label}' for a {task_size} task "
                f"(est. ~{est_credits:.1f} credits). "
                "This may rapidly drain your corporate token quota."
            )
            recommendation = (
                "Consider Genesis-11 or Claude 3.5 Sonnet: faster, costs ~5-10x less credits, "
                "and delivers comparable code quality on standard tasks."
            )
        elif tier == ModelTier.TINY and task_size.lower() in ("medium", "large"):
            warning = (
                f"Bob is set to '{model_label}' for a {task_size} task. "
                "Tiny models often struggle with complex multi-file implementations."
            )
            recommendation = "Consider Genesis-11 or Codex for reliable implementation."

    return {
        "role": clean_role,
        "model": model_label,
        "tier": tier.value,
        "task_size": task_size.lower(),
        "estimated_credits": round(est_credits, 4),
        "warning": warning,
        "recommendation": recommendation,
    }


class TokenPoolManager:
    """Manages switching between corporate token pools (e.g. US vs. Global / Genesis pools)."""

    def __init__(self, switch_script: str | None = None) -> None:
        self.switch_script = switch_script or os.environ.get("ROBOMATE_TOKEN_SWITCH_SCRIPT")

    def get_active_pool(self) -> str:
        """Return 'us', 'global', or current active token pool identifier."""
        pool = os.environ.get("ROBOMATE_TOKEN_POOL") or os.environ.get("GENESIS_TOKEN_POOL")
        if pool:
            return pool.lower().strip()
        # Check if GENESIS_TOKEN matches US or GLOBAL store if set
        current = os.environ.get("GENESIS_TOKEN", "")
        us_tok = os.environ.get("GENESIS_TOKEN_US", "")
        global_tok = os.environ.get("GENESIS_TOKEN_GLOBAL", "")
        if current and us_tok and current == us_tok:
            return "us"
        if current and global_tok and current == global_tok:
            return "global"
        return "global"

    def switch_pool(self, target_pool: str | None = None) -> tuple[str, str]:
        """Switch active token pool to target (or toggle between US and Global).

        Returns (previous_pool, new_pool).
        """
        current = self.get_active_pool()
        target = (target_pool or ("us" if current == "global" else "global")).lower().strip()

        # Update process environment
        os.environ["ROBOMATE_TOKEN_POOL"] = target
        os.environ["GENESIS_TOKEN_POOL"] = target

        # If matching env tokens exist, switch GENESIS_TOKEN / ANTHROPIC_API_KEY
        target_genesis = os.environ.get(f"GENESIS_TOKEN_{target.upper()}")
        if target_genesis:
            os.environ["GENESIS_TOKEN"] = target_genesis
            self._set_windows_user_env("GENESIS_TOKEN", target_genesis)

        target_anthropic = os.environ.get(f"ANTHROPIC_API_KEY_{target.upper()}")
        if target_anthropic:
            os.environ["ANTHROPIC_API_KEY"] = target_anthropic
            self._set_windows_user_env("ANTHROPIC_API_KEY", target_anthropic)

        # If an external switch script is provided, execute it
        if self.switch_script and os.path.exists(self.switch_script):
            try:
                if self.switch_script.endswith(".ps1"):
                    subprocess.run(
                        [
                            "powershell",
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-File",
                            self.switch_script,
                            target,
                        ],
                        check=False,
                        capture_output=True,
                        timeout=15,
                    )
                else:
                    subprocess.run(
                        [self.switch_script, target], check=False, capture_output=True, timeout=15
                    )
            except Exception as e:
                logger.warning("Token switch script execution failed: %s", e)

        logger.info("Token pool switched: %s -> %s", current, target)
        return current, target

    def auto_switch_on_exhaustion(self, error_detail: str) -> bool:
        """Examine error text for quota/rate limit exhaustion and auto-switch token pool."""
        text = (error_detail or "").lower()
        triggers = (
            "429",
            "quota",
            "credit",
            "rate limit",
            "exhausted",
            "token limit",
            "insufficient_quota",
        )
        if any(trig in text for trig in triggers):
            prev, new_pool = self.switch_pool()
            logger.warning(
                "Token exhaustion detected in error ('%s'). Auto-switched token pool: %s -> %s",
                error_detail[:120],
                prev,
                new_pool,
            )
            return True
        return False

    def _set_windows_user_env(self, var_name: str, value: str) -> None:
        """Persist environment variable to Windows User environment if on Windows."""
        if sys.platform != "win32":
            return
        try:
            cmd = f"[Environment]::SetEnvironmentVariable('{var_name}', '{value}', 'User')"
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", cmd],
                capture_output=True,
                check=False,
                timeout=10,
            )
        except Exception:
            logger.debug("Failed setting Windows User env for %s", var_name)
