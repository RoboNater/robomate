"""Persist certifier evidence without copying tool output or task transcripts."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

from agent_hub_common.registry import _locked as state_lock
from agent_hub_common.sharing import SHARING_RETRY_DELAYS_S, retry_sharing_violation

from .endurance import MIN_CYCLES, MIN_ELAPSED_S

ATTEMPTS_PER_BATCH = 3
MARKER = "<!-- robomate-certify "
Outcome = Literal["running", "setup failure", "failed", "passed"]


@dataclass(frozen=True)
class Configuration:
    harness: str
    version: str
    shared_install_version: str
    mode: str
    os: str
    robomate_version: str
    revision: str
    model: str
    provider: str
    effort: str
    grant_profile: str
    token_probe: str
    gitlab_host: str
    hold_s: float
    client_budget_s: float
    lost_after_s: float
    forge_transport: str = "local Git transport to a disposable bare repository"

    def fingerprint(self) -> str:
        return sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


@dataclass
class Attempt:
    identity: str
    configuration: Configuration
    join_line: str
    batch: int = 0
    outcome: Outcome = "running"
    started: bool = False
    evidence: dict[str, str] = field(default_factory=dict)

    def _render(self, passed: int, counted: int, setup_failures: int) -> str:
        cfg = self.configuration
        status = (
            "failed"
            if passed < counted
            else "passed"
            if passed == ATTEMPTS_PER_BATCH
            else "partial"
        )
        lines = [
            f"## Attempt {self.identity}",
            "",
            f"Recorded at {datetime.now(UTC).isoformat()}",
            "",
            f"Batch {self.batch} ({cfg.fingerprint()[:12]}) — **{status}**, "
            f"{passed}/{counted} counted attempts passed ({ATTEMPTS_PER_BATCH} required), "
            f"{setup_failures} setup failure(s).",
            "",
            f"Attempt outcome: **{self.outcome}**",
            "",
            f"Each passing attempt requires {MIN_CYCLES} completed cycles over "
            f"{MIN_ELAPSED_S / 60:g} minutes or longer.",
            "",
            "| Configuration | Value |",
            "| --- | --- |",
        ]
        lines.extend(f"| {key.replace('_', ' ')} | {value} |" for key, value in asdict(cfg).items())
        lines.extend(("", "Join line:", "", "```text", self.join_line, "```", ""))
        lines.extend(f"- **{key}** — {value}" for key, value in self.evidence.items())
        meta = {
            "attempt": self.identity,
            "tuple": cfg.fingerprint(),
            "batch": self.batch,
            "outcome": self.outcome,
        }
        return MARKER + json.dumps(meta, separators=(",", ":")) + " -->\n" + "\n".join(lines) + "\n"


def _read(path: Path) -> tuple[list[str], list[dict[str, object]]]:
    parts = (
        path.read_text(encoding="utf-8").split(MARKER)
        if path.exists()
        else ["# Robomate harness certification\n\n"]
    )
    metadata = [json.loads(part.split(" -->\n", 1)[0]) for part in parts[1:]]
    return parts, metadata


def record(
    path: Path, attempt: Attempt, *, new_batch: bool = False, previous_pattern: str | None = None
) -> Path:
    """Reserve a slot or record its outcome under the same file lock."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with state_lock(path.parent):
        fingerprint = attempt.configuration.fingerprint()
        parts, metadata = _read(path)
        if attempt.batch == 0:
            # A partial batch can span days. Its original file keeps the date
            # it started, and a requested new batch can use today's file.
            batch_files = [path]
            if previous_pattern is not None:
                batch_files.extend(
                    candidate
                    for candidate in path.parent.glob(previous_pattern)
                    if candidate != path
                )
            latest = 0
            latest_path = path
            for candidate in batch_files:
                _, rows = _read(candidate)
                for row in rows:
                    number = row.get("batch")
                    if (
                        row.get("tuple") == fingerprint
                        and isinstance(number, int)
                        and number > latest
                    ):
                        latest, latest_path = number, candidate
            attempt.batch = latest + 1 if new_batch or latest == 0 else latest
            if not new_batch and latest_path != path:
                path = latest_path
                parts, metadata = _read(path)
        matching = [row for row in metadata if row["tuple"] == fingerprint]
        if attempt.outcome == "running":
            slots = sum(
                row["batch"] == attempt.batch and row["outcome"] != "setup failure"
                for row in matching
            )
            if slots >= ATTEMPTS_PER_BATCH:
                raise ValueError("This batch has three attempts or reservations; use --new-batch")
        batch = [
            row["outcome"]
            for row in matching
            if row["batch"] == attempt.batch and row["attempt"] != attempt.identity
        ]
        batch.append(attempt.outcome)
        rendered = attempt._render(
            batch.count("passed"),
            batch.count("passed") + batch.count("failed"),
            batch.count("setup failure"),
        )
        # Keep completed evidence and other configurations in chronological order.
        # Replace only this invocation's reservation.
        for index, row in enumerate(metadata, start=1):
            if row["attempt"] == attempt.identity:
                if row["outcome"] != "running":
                    raise ValueError("Certification attempt ID already has a final outcome")
                parts.pop(index)
                break
        content = parts[0] + "".join(MARKER + part for part in parts[1:]) + rendered + "\n"
        fd, temporary = tempfile.mkstemp(prefix=".certify-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            retry_sharing_violation(lambda: os.replace(temporary, path), SHARING_RETRY_DELAYS_S)
        finally:
            Path(temporary).unlink(missing_ok=True)
    return path
