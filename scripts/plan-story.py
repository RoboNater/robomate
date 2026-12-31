#!/usr/bin/env python3
"""Denise: Fitness-for-work examination and pre-surgery decomposition.

Examines proposed work items for scope and issue hierarchy, determines if an issue
is cleared for standalone single-PR implementation, and generates pre-surgery
sub-feature decomposition plans and surgical tracking documents.

Usage:
    python3 scripts/plan-story.py RTR-4697
    python3 scripts/plan-story.py RTR-4697 --check-only
    python3 scripts/plan-story.py RTR-4697 --output-tracking RTR-4697_tracking.md
    python3 scripts/plan-story.py statement.md --issue-type Story
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_CLI_SRC = ROOT / "packages" / "cli" / "src"
_COMMON_SRC = ROOT / "packages" / "common" / "src"
for p in (_CLI_SRC, _COMMON_SRC):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from robomate.plan import run_plan_command  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Denise's fitness-for-work examination and pre-surgery check. "
            "Assesses issue scope, hierarchy, and generates surgical decomposition plans."
        )
    )
    parser.add_argument(
        "issue",
        metavar="ISSUE_OR_FILE",
        help="Jira issue key (e.g. RTR-4697) or statement/JSON file",
    )
    parser.add_argument(
        "--issue-type",
        metavar="TYPE",
        help="override issue type (e.g. Story, Task, Epic, Bug)",
    )
    parser.add_argument(
        "--summary",
        metavar="TEXT",
        help="override issue summary",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="run fitness examination only, omit decomposition plan",
    )
    parser.add_argument(
        "--pre-op",
        action="store_true",
        help="force pre-surgery decomposition check",
    )
    parser.add_argument(
        "--output-tracking",
        metavar="FILE",
        help="write generated markdown tracking ledger to FILE",
    )
    parser.add_argument(
        "--template",
        metavar="FILE",
        help="custom markdown template file path",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit structured JSON output",
    )

    args = parser.parse_args()
    return run_plan_command(
        args.issue,
        issue_type=args.issue_type,
        summary=args.summary,
        check_only=args.check_only,
        as_json=args.json,
        output_tracking=args.output_tracking,
        template_path=args.template,
    )


if __name__ == "__main__":
    sys.exit(main())
