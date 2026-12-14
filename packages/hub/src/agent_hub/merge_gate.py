"""The merge gate Alice evaluates immediately before merging (spec §4.2, §5 MERGE).

Deciding whether a PR may merge takes several `gh` calls and some easily
misread output: `gh pr checks` exits 1 both when checks fail and when there are
none, a cancelled run is neither a pass nor a failure, and a PR whose base has
moved on can be approved, green and still wrong to merge. This module does that
reading once, in code, and reports facts. What to do about each one — merge,
re-review, rebase, escalate — stays policy in Alice's skill.

Every `gh` call runs with stdin closed and stdout captured: the hub's own stdin
and stdout carry MCP framing (#7), and a child that inherited either would
corrupt it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from enum import StrEnum
from time import monotonic
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from agent_hub_common import SHA_HEX_40_RE

from .signals import Signals, Stopped, wait_or_stop

POLL_TIMEOUT_S = 60.0
# Matches `gh pr checks --watch`'s own default `--interval`.
POLL_INTERVAL_S = 10.0
GH_TIMEOUT_S = 30.0

# Each part lands in a `gh api` path, so none may be a dot segment or open
# with a hyphen. The optional `:443` is accepted for parity with the bound
# parser (r1-3): `gh` handles an explicit default port, and the unbound path
# (no hub_info: tests, `hub` entry point) is otherwise unchanged.
PR_URL_RE = re.compile(
    r"https://(?P<host>[A-Za-z0-9][A-Za-z0-9.-]*)(?::443)?"
    r"/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)"
    r"/(?P<repo>(?!\.\.?/)[A-Za-z0-9_.][A-Za-z0-9_.-]*)"
    r"/pull/(?P<number>[1-9][0-9]*)/?"
)

_HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?")
_OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
_REPO_RE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*")
_NUMBER_RE = re.compile(r"[1-9][0-9]*")
_SCP_ORIGIN_RE = re.compile(r"(?:[^@/:]+@)?(?P<host>[^@/:]+):(?P<path>[^/].*)")


class CiStatus(StrEnum):
    """The CI verdict over the PR's current head (§5 MERGE)."""

    PASS = "pass"
    FAIL = "fail"
    PENDING = "pending"
    CANCELLED = "cancelled"
    NO_CHECKS = "no_checks"
    NO_WORKFLOWS = "no_workflows"


class PrState(StrEnum):
    """Whether the PR is still open, and so still mergeable at all."""

    OPEN = "open"
    MERGED = "merged"
    CLOSED = "closed"


class Mergeable(StrEnum):
    """Whether the PR's head merges into its base without textual conflicts."""

    CLEAN = "clean"
    CONFLICTING = "conflicting"
    # GitHub computes mergeability lazily; the skill treats this as pending.
    UNKNOWN = "unknown"


# States that can resolve by themselves, so the gate waits on them.
_POLLED_CI = (CiStatus.PENDING, CiStatus.CANCELLED, CiStatus.NO_CHECKS)


class MergeGateError(RuntimeError):
    """The gate could not be evaluated; that is never permission to merge."""


@dataclass(frozen=True, slots=True)
class GhResult:
    returncode: int
    stdout: str
    stderr: str


GhRunner = Callable[[Sequence[str]], Awaitable[GhResult]]


async def run_gh(args: Sequence[str]) -> GhResult:
    """Run `gh` without letting it touch the hub's MCP stdin or stdout."""

    executable = shutil.which("gh")
    if executable is None:
        raise MergeGateError(
            "the gh CLI is not on PATH; ask the operator to install it and retry the gate"
        )
    # Never prompt: there is no terminal, and stdin belongs to MCP.
    env = os.environ | {"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
    process = await asyncio.create_subprocess_exec(
        executable,
        *args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        stdout, stderr = await _communicate(process, GH_TIMEOUT_S)
    except TimeoutError:
        raise MergeGateError(f"{_describe(args)} timed out after {GH_TIMEOUT_S:g} s") from None
    return GhResult(
        returncode=process.returncode if process.returncode is not None else -1,
        stdout=stdout.decode("utf-8", errors="replace"),
        stderr=stderr.decode("utf-8", errors="replace"),
    )


async def _communicate(
    process: asyncio.subprocess.Process, timeout_s: float
) -> tuple[bytes, bytes]:
    """Reap the query subprocess if its caller disconnects or times out."""

    try:
        return await asyncio.wait_for(process.communicate(), timeout_s)
    except (TimeoutError, asyncio.CancelledError):
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()
        raise


@dataclass(frozen=True, slots=True)
class PullRequestRef:
    url: str
    host: str
    owner: str
    repo: str
    number: int

    @classmethod
    def parse(cls, url: str) -> PullRequestRef:
        """Accept only a PR URL, so nothing reaches `gh` that it reads as a flag."""

        text = url.strip()
        match = PR_URL_RE.fullmatch(text)
        if match is None:
            raise ValueError(
                "pr_url must be an HTTPS pull request URL ending in /pull/<number>; "
                "copy the PR link from GitHub"
            )
        return cls(
            url=text.rstrip("/"),
            host=match["host"],
            owner=match["owner"],
            repo=match["repo"],
            number=int(match["number"]),
        )

    def api(self, path: str) -> list[str]:
        return ["api", f"--hostname={self.host}", f"repos/{self.owner}/{self.repo}/{path}"]


@dataclass(frozen=True, slots=True)
class GitHubProject:
    """The hub's own GitHub repository: the only one its gate will read (§10).

    The host and owner/repo come from the operator's `origin`, never from a PR
    URL, so a URL in a worker's result cannot point `gh` at another host or
    repository.
    """

    host: str
    owner: str
    repo: str

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def web_url(self) -> str:
        return f"https://{self.host}/{self.owner}/{self.repo}"

    @classmethod
    def from_origin(cls, origin: str) -> GitHubProject:
        """Parse an SSH, scp-style or HTTPS origin into its host and owner/repo.

        The web URL is assumed to be `https://<host>/<owner>/<repo>`. An origin
        that says otherwise — plain `http`, or HTTPS on a port other than 443 —
        is refused. `https://<host>:443/...` is accepted like the PR URLs are.
        """

        text = origin.strip()
        if "://" in text:
            try:
                # urlsplit rejects a malformed bracketed host; .port a bad port.
                parts = urlsplit(text)
                port = parts.port
                hostname = parts.hostname
            except ValueError:
                raise MergeGateError("the origin's host or port is malformed") from None
            scheme = parts.scheme.lower()
            if scheme not in ("https", "ssh"):
                raise MergeGateError(
                    f"the GitHub gate needs an https or ssh origin, not {scheme or 'none'}://"
                )
            if scheme == "https" and port not in (None, 443):
                raise MergeGateError(
                    f"GitHub on HTTPS port {port} is not supported; only the default port"
                )
            host = hostname or ""
            path = parts.path.removeprefix("/")
            if parts.query or parts.fragment:
                path = ""
        elif match := _SCP_ORIGIN_RE.fullmatch(text):
            host, path = match["host"], match["path"]
        else:
            raise MergeGateError("the origin is not an SSH or HTTPS remote URL")
        path = path.removesuffix("/").removesuffix(".git")
        segments = tuple(path.split("/"))
        if (
            len(segments) != 2
            or any(segment in (".", "..") for segment in segments)
            or not _OWNER_RE.fullmatch(segments[0])
            or not _REPO_RE.fullmatch(segments[1])
            or segments[1] in (".", "..")
        ):
            # Name the host only: an HTTPS origin's userinfo may hold a token.
            raise MergeGateError(
                f"cannot read a GitHub repository from the origin on host {host!r}"
            )
        if not _HOST_RE.fullmatch(host):
            raise MergeGateError(
                f"cannot read a GitHub repository from the origin on host {host!r}"
            )
        return cls(host=host.lower(), owner=segments[0], repo=segments[1])

    def parse_pr_url(self, url: str) -> PullRequestRef:
        """Accept only a pull request of this repository, so nothing else reaches `gh`.

        `https://<host>/<owner>/<repo>/pull/<n>` and nothing more: no userinfo,
        port other than 443, query, fragment, percent-encoding or dot segment.
        Surrounding whitespace is trimmed, as `PullRequestRef.parse` does; any
        left inside is refused. The host and owner/repo compare
        case-insensitively, as GitHub routes them. The returned ref carries the
        canonical URL built from this project's own spelling, so `gh pr view`,
        `gh pr checks` and every `gh api --hostname` call use the origin, never
        the caller's spelling (r1-4).
        """

        text = url.strip()

        def refuse(reason: str) -> MergeGateError:
            return MergeGateError(
                f"refusing pull request URL in pr_url: {reason}; "
                f"use {self.web_url}/pull/<number>. "
                f"this hub's GitHub repository is {self.web_url}"
            )

        if not text.isascii() or not text.isprintable() or " " in text:
            raise refuse("it contains whitespace, control or non-ASCII characters")
        if not text.startswith("https://"):
            raise refuse("only https:// is accepted")
        if "?" in text or "#" in text:
            raise refuse("a query or fragment is not accepted")
        if "%" in text or "\\" in text:
            raise refuse("percent-encoding and backslashes are not accepted")
        authority, _, path = text.removeprefix("https://").partition("/")
        if "@" in authority:
            raise refuse("userinfo is not accepted")
        host, colon, port = authority.partition(":")
        if colon and port != "443":
            raise refuse("only the default HTTPS port is accepted")
        if not _HOST_RE.fullmatch(host):
            raise refuse("the host is malformed")
        if host.lower() != self.host:
            raise refuse(f"host {host!r} is not this hub's GitHub host")
        # Allow one trailing slash, like the unbound parser; anything more is
        # a trailing path and refused below.
        path = path.removesuffix("/")
        segments = path.split("/")
        if len(segments) != 4 or segments[2] != "pull" or not _NUMBER_RE.fullmatch(segments[3]):
            raise refuse("the path must end at /pull/<n>")
        if (
            segments[0] in (".", "..")
            or segments[1] in (".", "..")
            or not _OWNER_RE.fullmatch(segments[0])
            or not _REPO_RE.fullmatch(segments[1])
        ):
            raise refuse("the owner or repo name is malformed")
        if [s.lower() for s in segments[:2]] != [self.owner.lower(), self.repo.lower()]:
            raise refuse("it is not this hub's repository")
        number = int(segments[3])
        return PullRequestRef(
            url=f"{self.web_url}/pull/{number}",
            host=self.host,
            owner=self.owner,
            repo=self.repo,
            number=number,
        )


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    bucket: str
    link: str


@dataclass(frozen=True, slots=True)
class GateReport:
    """What the gate saw. Merge only when the §5 MERGE invariant holds on it."""

    pr_url: str
    pr_state: PrState
    expected_head_sha: str
    current_head_sha: str
    head_matches: bool
    ci: CiStatus
    checks: list[Check]
    # The PR's base branch, the commit the PR's head is based on, and that
    # branch's current tip. The names follow the spec, where the base is main.
    base_ref: str
    base_sha: str
    main_sha: str
    base_behind_main: bool
    mergeable: Mergeable
    merge_state_status: str
    elapsed_s: float = 0.0
    # Forge-reported commit that completed the merge on the base branch.
    # GitHub mergeCommit is the squash/merge commit or final rebased commit.
    merged_sha: str | None = None
    # Every issue the forge will close when the change request merges. An open
    # change request whose description does not name each of them on a closing
    # line is refused rather than reported as mergeable (#897).
    closing_issues: list[int] = field(default_factory=list)


def _merged_sha(value: Any) -> str | None:
    """Validate optional merge evidence; never substitute an unmerged head."""

    if value is None:
        return None
    if not isinstance(value, str) or not SHA_HEX_40_RE.fullmatch(value):
        raise MergeGateError("forge reported a merge commit that is not a commit SHA")
    return value.lower()


def classify_checks(checks: Sequence[Check]) -> CiStatus | None:
    """Reduce check buckets to one verdict; None when no checks are reported.

    A failure is decisive. A cancelled run says nothing about the code and is
    reported ahead of pending, because only a superseding run clears it.
    Anything but `pass` or `skipping` keeps the gate from reading green.
    """

    if not checks:
        return None
    buckets = {check.bucket for check in checks}
    if "fail" in buckets:
        return CiStatus.FAIL
    if "cancel" in buckets:
        return CiStatus.CANCELLED
    if buckets <= {"pass", "skipping"}:
        return CiStatus.PASS
    return CiStatus.PENDING


def _pr_state(state: str) -> PrState:
    """Map GitHub's PR state; anything unrecognised is treated as closed."""

    if state == "OPEN":
        return PrState.OPEN
    return PrState.MERGED if state == "MERGED" else PrState.CLOSED


def _mergeable(mergeable: str, merge_state_status: str) -> Mergeable:
    if mergeable == "CONFLICTING" or merge_state_status == "DIRTY":
        return Mergeable.CONFLICTING
    if mergeable == "MERGEABLE":
        return Mergeable.CLEAN
    return Mergeable.UNKNOWN


# GitLab's default closing pattern adds implement/implements/implemented, but
# `Implements ...` is also how an ordinary opening sentence starts, so only the
# close/fix/resolve families count as an intended closing line here (#897).
_CLOSING_KEYWORD = r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)"
_CLOSING_LINE_RE = re.compile(
    rf"^\s*(?:[-*+]\s+|\d+[.)]\s+)?{_CLOSING_KEYWORD}\b:?\s*(?P<refs>.*)$",
    re.IGNORECASE,
)
# A whole closing line holds references only, separated by commas or "and",
# with an optional repeated keyword and optional final punctuation. Anything
# else on the line is prose, which the forge still closes from (#897, r1-1).
# The caller strips the refs first and this pattern has no trailing `\s*`, so a
# long run of spaces cannot backtrack quadratically (r2-6).
_REFERENCE_TOKEN = r"(?:[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)?#[1-9][0-9]*"
_REFERENCE_LIST_RE = re.compile(
    rf"{_REFERENCE_TOKEN}"
    rf"(?:\s*(?:,\s*(?:and\s+)?|and\s+)(?:{_CLOSING_KEYWORD}\s+)?{_REFERENCE_TOKEN})*"
    r"[.!]?",
    re.IGNORECASE,
)
_REFERENCE_RE = re.compile(
    r"(?:(?P<repo>[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+))?#(?P<number>[1-9][0-9]*)"
)
_REPO_PATH_RE = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
# A line that is itself a list item is an intended closing line wherever it
# sits; a heading above a closing line is structure, but a list item or quote
# above it may be prose that wrapped (r3-3).
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")

# Repository path, lowercased, or None for this change request's repository.
IssueRef = tuple[str | None, int]
# A forge-reported reference always names its repository.
ForgeRef = tuple[str, int]


def _is_list_item(line: str) -> bool:
    return _LIST_ITEM_RE.match(line) is not None


def _previous_allows_closing(previous: str | None) -> bool:
    """True when a closing line here does not continue wrapped prose.

    A blank line, a heading or another complete closing line separates an
    intended closing line. A non-blank prose, list-item or quote line above it
    does not: the fragment may have wrapped into a closing keyword (r2-1,
    r3-3).
    """

    if previous is None or not previous.strip():
        return True
    return _HEADING_RE.match(previous) is not None or _complete_closing_refs(previous) is not None


def _complete_closing_refs(line: str) -> str | None:
    """The reference list of a complete closing line, or None."""

    match = _CLOSING_LINE_RE.match(line)
    if match is None:
        return None
    refs = match["refs"].strip()
    return refs if _REFERENCE_LIST_RE.fullmatch(refs) else None


def intended_closing_issues(description: str) -> set[IssueRef]:
    """The issue references the description names on a closing line.

    A closing line is a keyword (close/fix/resolve, with an optional list
    marker and colon) followed only by references separated by commas or
    "and", with an optional repeated keyword; `- Closes #660` counts. A keyword
    in prose, a blockquote or a backtick example does not, and neither does a
    line with extra words after the references: the forge still closes the
    issue from those, which is the failure this gate catches. A non-list-item
    closing line that continues a non-blank, non-heading prose line is a
    wrapped fragment, not an intended line (r2-1, r3-3). Fenced code blocks
    are skipped.

    Each reference is `(repository, number)`, with `None` repository for a
    plain `#660` (this change request's repository) and a lowercased path for
    `owner/repo#660`.
    """

    issues: set[IssueRef] = set()
    in_fence = False
    previous: str | None = None
    for line in description.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            previous = line
            continue
        if in_fence:
            previous = line
            continue
        refs = _complete_closing_refs(line)
        if refs is not None and (_is_list_item(line) or _previous_allows_closing(previous)):
            for reference in _REFERENCE_RE.finditer(refs):
                repo = reference["repo"]
                issues.add((repo.lower() if repo else None, int(reference["number"])))
        previous = line
    return issues


def _own_paths(projects: Sequence[str]) -> set[str]:
    return {project.lower() for project in projects}


def _display_closing_ref(ref: IssueRef, projects: Sequence[str]) -> str:
    repo, number = ref
    if repo is None or repo.lower() in _own_paths(projects):
        return f"#{number}"
    return f"{repo}#{number}"


def unexpected_closing_issues(
    closing: Sequence[ForgeRef],
    description: str,
    *,
    projects: Sequence[str],
) -> list[ForgeRef]:
    """The forge's closing references the description does not name on a line."""

    intended = intended_closing_issues(description)
    own = _own_paths(projects)
    return [
        (repo, number)
        for repo, number in closing
        if (repo.lower(), number) not in intended
        and not (repo.lower() in own and (None, number) in intended)
    ]


def closing_issue_refusal(
    unexpected: Sequence[ForgeRef],
    closing: Sequence[ForgeRef],
    *,
    projects: Sequence[str],
) -> str:
    """Name the stray closing issue and how to fix the description (#897)."""

    extra = ", ".join(_display_closing_ref(ref, projects) for ref in unexpected)
    listed = ", ".join(_display_closing_ref(ref, projects) for ref in closing)
    example = _display_closing_ref(unexpected[0], projects)
    return (
        f"the change request closes {extra}, which its description does not name "
        "on a `Closes #N` line; reword the prose to drop the closing keyword "
        f'(for example "see {example}" or "tracked by {example}"), or put the issue '
        "on its own plain `Closes #N` line (after a blank line) if it is meant to "
        "close, or unlink it; then call check_merge_gate again. "
        f"closing_issues: {listed}"
    )


def _github_closing_issues(raw: Any) -> list[ForgeRef]:
    """Validate GitHub's closing-issue list, sorted and deduplicated.

    Each entry carries its repository, so a stray `other/repo#660` cannot pass
    beside an intended `#660` (#897, r1-4).
    """

    if not isinstance(raw, list):
        raise MergeGateError("gh pr view did not report the closing-issue list")
    refs: set[ForgeRef] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise MergeGateError("gh pr view reported a closing issue that is not an object")
        number = item.get("number")
        repository = item.get("repository")
        owner = repository.get("owner") if isinstance(repository, dict) else None
        login = owner.get("login") if isinstance(owner, dict) else None
        name = repository.get("name") if isinstance(repository, dict) else None
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            raise MergeGateError("gh pr view reported a closing issue without a number")
        if not isinstance(login, str) or not isinstance(name, str):
            raise MergeGateError("gh pr view reported a closing issue without a repository")
        path = f"{login}/{name}"
        if not _REPO_PATH_RE.fullmatch(path):
            raise MergeGateError("gh pr view reported a closing issue with a malformed repository")
        refs.add((path.lower(), number))
    return sorted(refs)


def ci_may_resolve(ci: CiStatus) -> bool:
    """True while a CI reading can still resolve without another gate call.

    The gate waits on these states to its own deadline. The hub's background
    CI watch uses the same set so that a push's first reading — `cancelled`
    for the superseded run, or `no_checks` before the new run registers — is
    never mistaken for that head's settlement (#810).
    """

    return ci in _POLLED_CI


def _settled(report: GateReport) -> bool:
    """True when waiting cannot change whether the gate passes."""

    if (
        report.pr_state is not PrState.OPEN
        or not report.head_matches
        or report.base_behind_main
        or report.mergeable is Mergeable.CONFLICTING
    ):
        return True
    return not ci_may_resolve(report.ci) and report.mergeable is not Mergeable.UNKNOWN


async def _poll_gate(
    snapshot: Callable[[], Awaitable[GateReport]],
    *,
    signals: Signals | None,
    sleep: Callable[[float], Awaitable[Any]],
    clock: Callable[[], float],
    poll_timeout_s: float,
    poll_interval_s: float,
    wait: bool,
) -> GateReport:
    """Read until the answer settles, the deadline passes, or the hub stops.

    A stopping hub ends a forge read inside the server's short graceful-shutdown
    grace period (#764), as the store's holds do (#522). The last report is
    returned when there is one; it is always unsettled, because a settled one
    returns at once, so a stopped wait can never read as permission to merge. A
    first read that never finished raises `MergeGateError`, which the
    transports report as gate-unavailable.
    """

    start = clock()
    deadline = start + poll_timeout_s
    report: GateReport | None = None
    while True:
        if signals is None:
            current = await snapshot()
        else:
            read = await wait_or_stop(signals, snapshot())
            if isinstance(read, Stopped):
                if report is None:
                    raise MergeGateError(
                        "the hub is shutting down; the merge gate was not evaluated"
                    )
                return replace(report, elapsed_s=round(clock() - start, 3))
            current = read
        report = current
        remaining = deadline - clock()
        if not wait or _settled(current) or remaining <= 0:
            return replace(current, elapsed_s=round(clock() - start, 3))
        step = min(poll_interval_s, remaining)
        if signals is None:
            await sleep(step)
        elif isinstance(await wait_or_stop(signals, sleep(step)), Stopped):
            return replace(current, elapsed_s=round(clock() - start, 3))


class ForgeGate(Protocol):
    """Protocol for forge-specific merge gate evaluations (spec §10)."""

    async def check(self, pr_url: str, expected_head_sha: str, *, wait: bool = True) -> GateReport:
        """Report head, CI, base freshness and mergeability for a change request.

        With `wait=False`, take one snapshot for the background CI watcher.
        """
        ...


@dataclass(slots=True)
class MergeGate:
    """Evaluate `check_merge_gate` (§4.2) through an injectable `gh` runner."""

    runner: GhRunner = run_gh
    poll_timeout_s: float = POLL_TIMEOUT_S
    poll_interval_s: float = POLL_INTERVAL_S
    clock: Callable[[], float] = monotonic
    sleep: Callable[[float], Awaitable[Any]] = field(default=asyncio.sleep)
    project: GitHubProject | None = None
    # When the hub's signals are wired in, a stop ends the wait inside the
    # server's graceful-shutdown grace period (#764).
    signals: Signals | None = None

    async def check(self, pr_url: str, expected_head_sha: str, *, wait: bool = True) -> GateReport:
        """Report head, CI, base freshness and mergeability for a PR.

        While CI is pending, cancelled or not yet reported, or GitHub has not
        finished computing mergeability, the gate re-reads everything every
        `poll_interval_s` for up to `poll_timeout_s`. It returns at once when
        the answer cannot improve by waiting: the PR is no longer open, the
        head has moved, the base is behind, or the PR conflicts.

        When bound to a `GitHubProject`, the URL must name that repository;
        anything else is refused with `MergeGateError` before any `gh` call.
        """

        if not SHA_HEX_40_RE.fullmatch(expected_head_sha):
            raise ValueError(
                "expected_head_sha must be a 40-character hex commit SHA; "
                "use the approved review or clean rebase head"
            )
        if self.project is not None:
            ref = self.project.parse_pr_url(pr_url)
        else:
            ref = PullRequestRef.parse(pr_url)
        expected = expected_head_sha.lower()
        return await _poll_gate(
            lambda: self._snapshot(ref, expected),
            signals=self.signals,
            sleep=self.sleep,
            clock=self.clock,
            poll_timeout_s=self.poll_timeout_s,
            poll_interval_s=self.poll_interval_s,
            wait=wait,
        )

    async def _snapshot(self, ref: PullRequestRef, expected: str) -> GateReport:
        view = await self._json(
            [
                "pr",
                "view",
                ref.url,
                "--json",
                "state,headRefOid,baseRefName,mergeable,mergeStateStatus,mergeCommit,"
                "body,closingIssuesReferences,url",
            ]
        )
        body = _string(view, "body")
        closing_refs = _github_closing_issues(view.get("closingIssuesReferences"))
        closing_issues = sorted({number for _, number in closing_refs})
        try:
            current = PullRequestRef.parse(_string(view, "url"))
        except ValueError as exc:
            raise MergeGateError("gh pr view reported an unreadable URL") from exc
        if current.host.lower() != ref.host.lower():
            raise MergeGateError("gh pr view reported a URL on another forge host")
        projects = (f"{ref.owner}/{ref.repo}", f"{current.owner}/{current.repo}")
        pr_state = _pr_state(_string(view, "state"))
        if pr_state is PrState.OPEN:
            unexpected = unexpected_closing_issues(closing_refs, body, projects=projects)
            if unexpected:
                raise MergeGateError(
                    closing_issue_refusal(unexpected, closing_refs, projects=projects)
                )
        head = _string(view, "headRefOid").lower()
        if not SHA_HEX_40_RE.fullmatch(head):
            raise MergeGateError("gh pr view reported a head that is not a commit SHA")
        base_ref = _string(view, "baseRefName")
        merge_state_status = _string(view, "mergeStateStatus")
        checks = await self._checks(ref)
        ci = classify_checks(checks)
        if ci is None:
            # No checks yet is a race right after a push; no workflows at all
            # is a misconfigured repository, and waiting will not fix it.
            workflows = await self._workflow_count(ref)
            ci = CiStatus.NO_CHECKS if workflows else CiStatus.NO_WORKFLOWS
        compare = await self._json(
            ref.api(f"compare/{quote(base_ref, safe='/')}...{head}")
            + [
                "--jq",
                "{behind_by: .behind_by, base_commit: .base_commit.sha,"
                " merge_base_commit: .merge_base_commit.sha}",
            ]
        )
        behind_by = compare.get("behind_by")
        if not isinstance(behind_by, int) or isinstance(behind_by, bool):
            raise MergeGateError("gh api compare did not report behind_by")
        merge_commit = view.get("mergeCommit")
        merged_sha = (
            _merged_sha(merge_commit.get("oid"))
            if pr_state is PrState.MERGED and isinstance(merge_commit, dict)
            else None
        )
        return GateReport(
            pr_url=ref.url,
            pr_state=pr_state,
            merged_sha=merged_sha,
            expected_head_sha=expected,
            current_head_sha=head,
            head_matches=head == expected,
            ci=ci,
            checks=checks,
            base_ref=base_ref,
            base_sha=_string(compare, "merge_base_commit").lower(),
            main_sha=_string(compare, "base_commit").lower(),
            base_behind_main=behind_by > 0,
            mergeable=_mergeable(_string(view, "mergeable"), merge_state_status),
            merge_state_status=merge_state_status,
            closing_issues=closing_issues,
        )

    async def _checks(self, ref: PullRequestRef) -> list[Check]:
        args = ["pr", "checks", ref.url, "--json", "name,bucket,link"]
        result = await self.runner(args)
        text = result.stdout.strip()
        # Parse before trusting the exit code: gh exits non-zero for states
        # that still print a complete check list.
        if text:
            try:
                data: Any = json.loads(text)
            except json.JSONDecodeError:
                data = None
            if isinstance(data, list):
                return [_check(item) for item in data]
        elif result.returncode == 0:
            return []
        if "no checks reported" in result.stderr:
            return []
        raise _failure(args, result)

    async def _workflow_count(self, ref: PullRequestRef) -> int:
        args = ref.api("actions/workflows") + ["--jq", ".total_count"]
        result = await self.runner(args)
        try:
            count: Any = json.loads(result.stdout) if result.returncode == 0 else None
        except json.JSONDecodeError:
            count = None
        if not isinstance(count, int) or isinstance(count, bool):
            raise _failure(args, result)
        return count

    async def _json(self, args: list[str]) -> dict[str, Any]:
        result = await self.runner(args)
        if result.returncode != 0:
            raise _failure(args, result)
        try:
            data: Any = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise MergeGateError(f"{_describe(args)} printed invalid JSON") from exc
        if not isinstance(data, dict):
            raise MergeGateError(f"{_describe(args)} did not print a JSON object")
        return data


def _string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise MergeGateError(f"gh output is missing {key}")
    return value


def _check(item: Any) -> Check:
    if not isinstance(item, dict):
        raise MergeGateError("gh pr checks printed a check that is not an object")
    return Check(
        name=str(item.get("name", "")),
        bucket=str(item.get("bucket", "")),
        link=str(item.get("link", "")),
    )


def _describe(args: Sequence[str]) -> str:
    """Name a call for an error: `gh pr view`, or `gh api <path>`."""

    if args[:1] == ["api"] and len(args) >= 3:
        return f"gh api {args[2]}"
    return "gh " + " ".join(args[:2])


def _failure(args: Sequence[str], result: GhResult) -> MergeGateError:
    return MergeGateError(_forge_failure(_describe(args), result.returncode, result.stderr))


def _forge_failure(command: str, returncode: int, output: str) -> str:
    # Raw forge output can include credentials. Keep the machine-readable status.
    match = re.search(r"\bHTTP [45][0-9]{2}\b", output)
    detail = match[0] if match else f"exit {returncode}"
    return (
        f"{command} failed: {detail}. Ask the operator to verify forge access from "
        "the hub, then retry check_merge_gate"
    )


GitHubGate = MergeGate


@dataclass(frozen=True, slots=True)
class UnboundGitHubGate:
    """The gate of a GitHub hub whose origin names no supported repository.

    The hub still serves; every gate call fails closed with the reason.
    """

    reason: str

    async def check(self, pr_url: str, expected_head_sha: str, *, wait: bool = True) -> GateReport:
        raise MergeGateError(f"the GitHub merge gate is unavailable: {self.reason}")


__all__ = [
    "Check",
    "CiStatus",
    "ForgeGate",
    "GateReport",
    "GhResult",
    "GhRunner",
    "GitHubGate",
    "GitHubProject",
    "MergeGate",
    "MergeGateError",
    "Mergeable",
    "POLL_INTERVAL_S",
    "POLL_TIMEOUT_S",
    "PrState",
    "PullRequestRef",
    "UnboundGitHubGate",
    "classify_checks",
    "closing_issue_refusal",
    "intended_closing_issues",
    "run_gh",
    "unexpected_closing_issues",
]
