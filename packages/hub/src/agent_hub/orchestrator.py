"""Alice's §4.2 operations, independent of the transport that carries them.

The stdio MCP server (`agent_hub.mcp`) and the `/rpc` route (`agent_hub.rpc`)
both call these methods. Their names, signatures and docstrings, which are the
tools' schemas, live in `agent_hub_common.orchestrator_tools` (#47).
"""

import logging
import re
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from time import monotonic
from typing import Any, Literal

from agent_hub_common import HubSettings, TaskState, WorkflowPolicy, WorkflowStatus
from agent_hub_common.orchestrator_tools import (
    CloseoutTimeout,
    Lease,
    OrchestratorTools,
    PositiveId,
    Sha,
    Timeout,
    WorkflowStatusInput,
)
from agent_hub_common.waits import FALLBACK_WAIT_S

from .merge_gate import ForgeGate, MergeGate
from .rpc_errors import error_code
from .store import ConflictError, HubStore


@dataclass(frozen=True, slots=True)
class Caller:
    """Who an operation runs for, as recorded on the rows it writes (#128)."""

    actor: str
    session: str | None
    wait_timeout_s: float | None = None


# The operator acts through the operator channel, never in a session.
OPERATOR = Caller("operator", None)

# Set by the transport around each call. A context variable rather than an
# argument, because each method's signature is its tool's schema.
CALLER: ContextVar[Caller | None] = ContextVar("robomate_caller", default=None)

logger = logging.getLogger(__name__)

# #900: Alice's review assignments had been steering the reviewer's materiality
# judgement. The guides forbid it, and this warning catches the hub's own words.
# The pattern matches a verdict ("is/normally/not material", "materiality as
# before", "treat this as material"), not the noun alone, so the neutral
# instruction the guide prescribes ("Judge materiality from the diff...") does
# not warn.
REVIEW_STEERING_RE = re.compile(
    r"\b(?:is|are|was|were|isn't|not|normally|probably|likely|clearly|definitely|obviously)"
    r"\s+material(?:ity)?\b"
    r"|\b(?:non-?|im)material\b"
    r"|\bmateriality\s+(?:as|is|was|stays|remains)\b"
    r"|\bas\s+(?:material|non-?material|immaterial)\b"
    r"|wait for (?:\w+\s+){0,3}?CI\b",
    re.IGNORECASE,
)
REVIEW_STEERING_WARNING = (
    "the review instructions state or hint at materiality or a wait for CI; a review "
    "assignment leaves both to the reviewer's judgement from the diff (#900). Do not "
    "repeat the statement or hint in a later assignment."
)

# #1041: the same steering reached implementers. A finding or fix assignment
# that asks the implementer to wait for CI, or to confirm CI results or
# evidence for a platform only CI can run at the next head, makes it wait
# although its guide says to submit with CI pending and leave that evidence
# to the reviewer. The patterns match affirmative steering only: a negated
# wait ("do not wait for CI") and the guide's neutral wording ("Submit with
# CI pending; the reviewer confirms CI evidence.") do not warn.
# #1168: a CI-REPAIR assignment has to name the failed check it is to
# diagnose, so a `check` match that describes a failed check ("Check the
# failed windows CI step...") does not warn, and a bare noun label such as
# "CI failure evidence: run 123..." is not steering on its own: the
# CI-evidence pattern is governed by a confirm/provide/return-style verb.
# Wait steering is evaluated in its own pass (#1168 r1-1), so an excluded
# non-wait match that spans a later "wait for CI" cannot hide it, and a
# wait match always warns on its own terms ("Fix the failure, then wait
# for Windows CI"), failed wording notwithstanding.
_IMPLEMENTER_WAIT_RE = re.compile(
    r"\bwait(?:s|ing|ed)?\b[^.;:]{0,60}?\bCI\b"
    r"|\bwait(?:s|ing|ed)?\b[^.;:]{0,60}?\bchecks?\b",
    re.IGNORECASE,
)
_IMPLEMENTER_NONWAIT_RE = re.compile(
    r"\b(?:confirm|verify|check|provide|supply|return|report|bring|include|attach)\w*\b[^.;:]{0,80}?\bCI\b"
    r"|\b(?:confirm|verify|check|provide|supply|return|report|bring|include|attach)\w*\b[^.;:]{0,80}?\bwindows\b[^.;:]{0,60}?\b(?:evidence|step|job|checks?|CI)\b"
    r"|\bsubmit\s+with\b(?:(?!,|\breviewer\b)[^.;:]){0,60}?\bCI\b(?:(?!,|\breviewer\b)[^.;:]){0,40}?\bevidence\b",
    re.IGNORECASE,
)
IMPLEMENTER_STEERING_RE = re.compile(
    _IMPLEMENTER_WAIT_RE.pattern + "|" + _IMPLEMENTER_NONWAIT_RE.pattern,
    re.IGNORECASE,
)
IMPLEMENTER_STEERING_WARNING = (
    "the implementer instructions ask the implementer to wait for or confirm CI; an "
    "implementer assignment leaves CI evidence to the reviewer: say to submit with "
    "CI pending and let the reviewer confirm it (#1041). Do not repeat the steering "
    "in a later assignment."
)


def _clause_before(text: str, pos: int) -> str:
    """The text in the same clause before `pos` (after the last ., ;, : or newline)."""

    start = max(
        text.rfind(".", 0, pos),
        text.rfind(";", 0, pos),
        text.rfind(":", 0, pos),
        text.rfind("\n", 0, pos),
    )
    return text[start + 1 : pos]


def review_steering_warning(role: str, instructions: str) -> str | None:
    """The warning for a review assignment that steers, or None when it does not."""

    if role != "reviewer":
        return None
    for match in REVIEW_STEERING_RE.finditer(instructions):
        # "Decide whether the change is material..." asks for the judgement
        # rather than stating one, so it is the reviewer's to make.
        clause = _clause_before(instructions, match.start())
        if re.search(
            r"\b(?:judge|decide|determine|assess|evaluate|whether)\b", clause, re.IGNORECASE
        ):
            continue
        return REVIEW_STEERING_WARNING
    return None


def _clause_words_before(text: str, pos: int) -> list[str]:
    """Words in the same clause before `pos`, lower-cased.

    The clause ends at `.`/`;`/`:`/newline (commas stay inside it, so a
    coordinated verb after a comma is in scope) (#1168 r1-3).
    """

    return [word.lower() for word in re.findall(r"[A-Za-z']+", _clause_before(text, pos))]


def _clause_segments_before(text: str, pos: int) -> list[list[str]]:
    """Comma-delimited segments of the clause before `pos`, lower-cased words."""

    return [
        [word.lower() for word in re.findall(r"[A-Za-z']+", part)]
        for part in _clause_before(text, pos).split(",")
    ]


_NEGATION_ADVERBS = {"also", "even", "ever", "just", "normally", "really", "still"}
_LIGHT_AFTER_NEGATION = {"to"}


def _negates_matched_verb(
    words: list[str], verb: str, segments: list[list[str]] | None = None
) -> bool:
    """Whether a negation in `words` governs the matched verb (#1168).

    The negation must reach this verb: directly ("do not wait", "never
    confirm", "don't wait"), through a light verb ("not to wait", "do not
    ever wait"), through "need to"/"have to" ("you don't need to wait",
    "you do not have to wait"), through a coordinated verb ("do not poll
    or wait", "do not wait for CI, or confirm CI results"), or through a
    complement verb before a gerund ("do not block waiting", "do not
    spend time waiting"), or an infinitive complement ("you are not
    required to wait", "do not try to confirm"). Coordination with "and"
    reaches only a single verb ("do not submit and wait"); the longer
    reach is kept for "or" ("do not poll or wait") (#1168 r2-2, r2-4).
    A "then" between the negation and this verb starts a new sequential
    instruction outside the negation ("Do not change unrelated files,
    then wait for Windows CI." still warns) (#1168 r1-1, r1-3).
    """

    # A comma list headed by a negated wait ending in CI/checks carries
    # that negation to a later bare list item ("do not wait for CI,
    # confirm CI results, or return CI evidence"); a negated wait for
    # something else ("do not wait for the reviewer, confirm CI
    # yourself"), or one qualified past it ("do not wait for CI on the
    # old head, confirm CI at the new head"), does not (#1168 r3-1, r4-1,
    # r5-1).
    if segments and len(segments) > 1 and not segments[-1]:
        first = segments[0]
        for index in range(len(first) - 1, -1, -1):
            word = first[index]
            is_no_need = word == "no" and first[index + 1 : index + 3] == ["need", "to"]
            if word not in {"not", "never"} and not word.endswith("n't") and not is_no_need:
                continue
            rest = first[index + 1 :]
            while rest and rest[0] in _NEGATION_ADVERBS:
                rest = rest[1:]
            if rest[:2] in (["need", "to"], ["have", "to"]):
                rest = rest[2:]
            if (
                rest
                and rest[0].startswith("wait")
                and (first[-1] == "ci" or first[-1].startswith("check"))
            ):
                return True
            break
    segment_start = sum(len(part) for part in segments[:-1]) if segments else 0
    for index in range(len(words) - 1, -1, -1):
        word = words[index]
        is_no_need = word == "no" and words[index + 1 : index + 3] == ["need", "to"]
        if word not in {"not", "never"} and not word.endswith("n't") and not is_no_need:
            continue
        middle = words[index + 1 :]
        while middle and middle[0] in _NEGATION_ADVERBS:
            middle = middle[1:]
        if middle[:2] in (["need", "to"], ["have", "to"]):
            middle = middle[2:]
        while middle and middle[0] in _NEGATION_ADVERBS:
            middle = middle[1:]
        if "then" in middle:
            continue
        if not middle or all(token in _LIGHT_AFTER_NEGATION for token in middle):
            return True
        if middle[-1] == "or" and len(middle) > 1 and not middle[0].endswith("ing"):
            return True
        if middle[-1] == "and" and len(middle) == 2 and not middle[0].endswith("ing"):
            return True
        if (
            verb.endswith("ing")
            and 1 <= len(middle) <= 2
            and not middle[0].endswith("ing")
            and not any(token in {"before", "prior", "until", "without"} for token in middle)
        ):
            return True
        # An infinitive complement only reaches from the negation's own
        # comma segment, over at most three words, never through
        # "forget to"/"fail to"/"neglect to"/"prior to" (which invert or
        # defer the negation), and never across and/but/so into the next
        # clause ("do not rebase and remember to wait") (#1168 r4-1, r5-1).
        if (
            len(middle) > 1
            and len(middle) <= 4
            and middle[-1] == "to"
            and middle[-2] not in {"fail", "forget", "neglect", "prior"}
            and index >= segment_start
            and not any(token in {"and", "but", "so"} for token in middle)
        ):
            return True
    return False


def _reviewer_is_matched_subject(
    words: list[str], verb: str, segments: list[list[str]] | None = None
) -> bool:
    """Whether the reviewer is the subject of the verb after `words`.

    "The reviewer confirms...", "the reviewer will confirm...",
    "the reviewer independently confirms...", "Reviewer charlie
    confirms..." and "The reviewer, not you, confirms..." assign the
    confirmation elsewhere, as do "let the reviewer confirm...", "push
    the fix and the reviewer will confirm..." and "the reviewer to
    confirm...". A reviewer merely mentioned as the object of an earlier
    verb ("ask the reviewer, then confirm..."), or a reviewer headed
    clause whose later instruction is aimed at the implementer ("the
    reviewer requested changes, address them and wait..."), does not
    (#1168 r1-6, r2-1, r2-4).
    """

    if "reviewer" not in words:
        return False
    index = len(words) - 1 - words[::-1].index("reviewer")
    after = words[index + 1 :]
    if after == ["to"]:
        return True
    # The reviewer's own sub-clause starts after the last coordinating
    # boundary before it ("push the fix and the reviewer will..."), or at
    # the last comma before it ("submit with CI pending, the reviewer
    # confirms...") (#1168 r3-1).
    prefix = words[:index]
    if segments:
        for part in reversed(segments):
            if "reviewer" in part:
                prefix = part[: len(part) - 1 - part[::-1].index("reviewer")]
                break
    boundary = max(
        (i for i, token in enumerate(prefix) if token in {"and", "or", "so", "then"}),
        default=-1,
    )
    segment = prefix[boundary + 1 :]
    determiners = {
        "a",
        "an",
        "her",
        "his",
        "my",
        "our",
        "that",
        "the",
        "their",
        "these",
        "this",
        "those",
        "your",
    }
    modifiers = {*determiners, *_NEGATION_ADVERBS}
    let_subject = bool(segment) and (
        segment[-1] == "let"
        or (len(segment) > 1 and segment[-2] == "let" and segment[-1] in determiners)
    )
    if not let_subject and not all(token in modifiers or token.endswith("'s") for token in segment):
        return False
    # Only auxiliaries, adverbs, one name, or a "not you" parenthetical
    # may sit between the reviewer and its verb (#1168 r2-1).
    auxiliaries = {
        "are",
        "be",
        "been",
        "being",
        "can",
        "could",
        "does",
        "has",
        "have",
        "is",
        "may",
        "might",
        "must",
        "shall",
        "should",
        "was",
        "were",
        "will",
        "would",
    }
    tokens = list(after)
    for i in range(len(tokens) - 1):
        if tokens[i : i + 2] == ["not", "you"]:
            del tokens[i : i + 2]
            break
    adverbs = {*_NEGATION_ADVERBS, "now", "then", "themselves"}
    arbitrary = [
        (i, token)
        for i, token in enumerate(tokens)
        if token not in auxiliaries and token not in adverbs and not token.endswith("ly")
    ]
    if len(arbitrary) > 1:
        return False
    if arbitrary:
        position, token = arbitrary[0]
        # A name sits immediately after "reviewer" ("reviewer charlie
        # confirms..."); a later stray token belongs to a clause of its
        # own ("the reviewer is done, now wait...") (#1168 r3-3).
        if token in {"and", "or"} or position != 0 or token.endswith("ing"):
            return False
        # One name token needs a finite verb form or an auxiliary to agree
        # with it.
        if not (verb.endswith("s") or any(token in auxiliaries for token in tokens)):
            return False
    return True


def _describes_failed_check(match: re.Match[str], instructions: str) -> bool:
    """Whether a `check` match names a failed check to diagnose (#1168).

    The failed/failure wording must sit in the matched span or in the
    next few words of the same sub-clause, tied to the named check: the
    matched "Check the failed windows CI..." or "check CI failure...".
    Only `check` gets this exclusion: asking to confirm or verify that a
    previously failed check now passes is the #1041 steering (#1168 r1-2).
    """

    rest = instructions[match.end() :]
    cut = len(rest)
    for delimiter in ".;:,\n":
        index = rest.find(delimiter)
        if index != -1:
            cut = min(cut, index)
    following = " ".join(re.findall(r"[A-Za-z']+", rest[:cut])[:3])
    window = f"{match.group(0)} {following}"
    return re.search(r"\b(?:failed|failure|failing)\b", window, re.IGNORECASE) is not None


def _asks_for_passing_result(match: re.Match[str], instructions: str) -> bool:
    """Whether the match's sub-clause asks for a passing result (#1168 r2-3).

    The search covers the matched span itself ("check ... now passes in
    windows CI") plus the rest of its comma-delimited sub-clause, and
    nothing beyond: a passing word in a later sub-clause ("...and submit
    when the local suite passes") is not part of this check, and neither
    is one inside a later "once"/"when" condition in the same sub-clause
    ("...and push once the local tests pass", #1168 r3-1) -- unless the
    condition is about the check itself ("confirm when it passes",
    #1168 r4-2).
    """

    rest = instructions[match.end() :]
    cut = len(rest)
    for delimiter in ".;:,\n":
        index = rest.find(delimiter)
        if index != -1:
            cut = min(cut, index)
    pattern = r"\b(?:passes|passing|pass|green|succeeded|succeeds|successful|successfully)\b"
    if re.search(pattern, match.group(0), re.IGNORECASE):
        return True
    following = [word.lower() for word in re.findall(r"[A-Za-z']+", rest[:cut])]
    for index, token in enumerate(following):
        if token in {"once", "when"} and not (
            index + 1 < len(following) and following[index + 1] == "it"
        ):
            following = following[:index]
            break
    return re.search(pattern, " ".join(following), re.IGNORECASE) is not None


def _matched_verb(match: re.Match[str]) -> str:
    verb_match = re.match(r"[A-Za-z']+", match.group(0))
    return verb_match.group(0).lower() if verb_match else ""


def implementer_steering_warning(role: str, instructions: str) -> str | None:
    """The warning for an implementer assignment that steers toward CI, or None."""

    if role != "implementer":
        return None
    # Wait steering is evaluated independently first (#1168 r1-1): a
    # non-wait match excluded below can span a later "wait", and must not
    # hide it. A negated or reviewer-assigned wait is prescribed wording.
    for match in _IMPLEMENTER_WAIT_RE.finditer(instructions):
        words = _clause_words_before(instructions, match.start())
        segments = _clause_segments_before(instructions, match.start())
        if _negates_matched_verb(words, _matched_verb(match), segments):
            continue
        if _reviewer_is_matched_subject(words, _matched_verb(match), segments):
            continue
        return IMPLEMENTER_STEERING_WARNING
    for match in _IMPLEMENTER_NONWAIT_RE.finditer(instructions):
        words = _clause_words_before(instructions, match.start())
        segments = _clause_segments_before(instructions, match.start())
        verb = _matched_verb(match)
        # A negated verb is the prescribed wording, not steering, but the
        # negation must govern this verb (#1168 r1-3).
        if _negates_matched_verb(words, verb, segments):
            continue
        # "The reviewer confirms..." assigns the confirmation elsewhere.
        if _reviewer_is_matched_subject(words, verb, segments):
            continue
        # Naming the failed check to diagnose is a CI-REPAIR assignment's
        # job, not steering -- but only for `check`, and only when the
        # text does not ask for a passing result (#1168 r1-2).
        if (
            verb.startswith("check")
            and _describes_failed_check(match, instructions)
            and not _asks_for_passing_result(match, instructions)
        ):
            continue
        return IMPLEMENTER_STEERING_WARNING
    return None


def assignment_steering_warning(role: str, instructions: str) -> str | None:
    """The steering warning for an assignment of this role, or None when it is clean."""

    return review_steering_warning(role, instructions) or implementer_steering_warning(
        role, instructions
    )


class OrchestratorOps(OrchestratorTools):
    """The orchestrator operations over one store and merge gate."""

    def __init__(
        self,
        store: HubStore,
        gate: ForgeGate | None = None,
        *,
        caller: Caller | None = None,
        settings: HubSettings | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.gate: ForgeGate = gate if gate is not None else MergeGate()
        # Used only when the transport sets no CALLER: the in-process server,
        # which has a single caller.
        self.caller = caller

    def bounded_wait(
        self, timeout_s: float | None, *, max_hold_s: float = FALLBACK_WAIT_S
    ) -> float:
        if self.settings is not None:
            return self.settings.bounded_wait(timeout_s, max_hold_s=max_hold_s)
        return min(FALLBACK_WAIT_S if timeout_s is None else timeout_s, max_hold_s)

    def _caller(self) -> Caller:
        caller = CALLER.get() or self.caller
        if caller is None:
            raise RuntimeError("no caller to attribute this operation to")
        return caller

    async def request_closeout_reports(
        self, run_id: str, timeout_s: CloseoutTimeout | None = None
    ) -> dict[str, Any]:
        caller = self._caller()
        return self.store.request_closeout_reports(
            run_id, caller.actor, caller.session or "", timeout_s
        )

    async def submit_closeout_report(self, run_id: str, report: dict[str, Any]) -> dict[str, Any]:
        caller = self._caller()
        return self.store.submit_closeout_report(
            run_id, caller.actor, caller.session or "", "orchestrator", report
        )

    async def get_closeout_reports(self, run_id: str) -> dict[str, Any]:
        return self.store.get_closeout_reports(run_id)

    async def get_state(self, full: bool = False) -> dict[str, Any]:
        return self.store.get_state(full=full)

    async def get_statement(self, sha256: str) -> dict[str, Any]:
        return self.store.get_statement(sha256)

    async def start_workflow(
        self, statement: str | None = None, policy: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        workflow_id = self.store.start_workflow(statement, policy)
        validated = WorkflowPolicy.model_validate(dict(policy or {})).model_dump(
            mode="json", exclude_unset=True
        )
        state = self.store.get_state()
        workflow = state["workflow"]
        if workflow is not None and workflow["id"] == workflow_id:
            return {
                "id": workflow_id,
                "run_id": workflow.get("run_id"),
                "goal": workflow["goal"],
                "policy": workflow["policy"],
                "status": workflow["status"],
            }
        queued = [q for q in state["queue"] if q["workflow_id"] == workflow_id]
        if queued:
            return {
                "id": workflow_id,
                "run_id": queued[0]["run_id"],
                "goal": queued[0]["goal"],
                "policy": validated,
                "status": "queued",
            }
        previous = state.get("previous_run") or {}
        if previous.get("workflow_id") == workflow_id:
            return {
                "id": workflow_id,
                "run_id": previous.get("run_id"),
                "goal": previous.get("goal"),
                "policy": validated,
                "status": previous.get("status"),
            }
        raise RuntimeError("start_workflow returned an unknown workflow")

    async def wait_for_event(
        self, timeout_s: Timeout | None = None, ack: str | None = None
    ) -> dict[str, Any]:
        caller = CALLER.get()
        effective = caller.wait_timeout_s if caller is not None else None
        if effective is None:
            effective = self.bounded_wait(timeout_s)
        event = await self.store.wait_for_event(timeout_s=effective, ack=ack)
        return {"event": None if event is None else asdict(event)}

    async def assign_task(
        self,
        agent: str,
        role: str,
        title: str,
        instructions: str,
        event_id: int,
        lease_min: Lease = 30,
        pr_head_sha: Sha | None = None,
        start_from: str | None = None,
    ) -> dict[str, Any]:
        task = asdict(
            self.store.assign_task(
                agent,
                role,
                title,
                instructions,
                lease_min,
                pr_head_sha,
                source_event_id=event_id,
                start_from=start_from,
            )
        )
        if warning := assignment_steering_warning(role, instructions):
            task["warning"] = warning
        return task

    async def check_merge_gate(self, pr_url: str, expected_head_sha: Sha) -> dict[str, Any]:
        workflow_id = self.store.refuse_while_escalated("check_merge_gate")
        started = monotonic()
        try:
            report = await self.gate.check(pr_url, expected_head_sha)
        except Exception as exc:
            self.store.record_gate_reading(
                pr_url,
                expected_head_sha,
                error_code=error_code(exc),
                elapsed_s=round(monotonic() - started, 3),
                workflow_id=workflow_id,
            )
            raise
        self.store.record_gate_reading(
            pr_url,
            expected_head_sha,
            report=report,
            elapsed_s=report.elapsed_s,
            workflow_id=workflow_id,
        )
        payload = asdict(report)
        guidance = []
        if not report.head_matches:
            guidance.append("Obtain a typed review for current_head_sha before merging.")
        if report.pr_state == "closed":
            guidance.append("The merge gate requires an open PR/MR. Escalate with ask_user.")
        if report.base_behind_main:
            guidance.append("Assign a rebase for the approved head and check the gate again.")
        if report.mergeable == "conflicting":
            guidance.append("Assign a rebase to resolve conflicts and review the resolved head.")
        elif report.mergeable == "unknown":
            guidance.append("Recheck the gate after the forge computes mergeability.")
        if report.ci == "fail":
            guidance.append(
                "Read the failed checks and coordinate a fix before rechecking the gate."
            )
        elif report.ci in ("pending", "no_checks"):
            guidance.append("Use wait_for_event for CI on the current head, then recheck the gate.")
        elif report.ci == "cancelled":
            guidance.append("Inspect the cancelled checks on the forge and recheck after CI runs.")
        elif report.ci == "no_workflows":
            guidance.append("Check the run's allow_no_ci policy before proceeding.")
        if guidance:
            payload["guidance"] = guidance
        return payload

    async def reply(self, task_id: str, text: str, message_id: int) -> dict[str, bool]:
        applied = self.store.reply(task_id, text, message_id=message_id)
        return {"ok": True, "applied": applied}

    async def set_task_state(
        self, task_id: str, state: Literal["canceled", "failed"], note: str
    ) -> dict[str, Any]:
        return asdict(self.store.set_task_state(task_id, TaskState(state), note))

    async def release_agent(self, agent: str) -> dict[str, Any]:
        caller = self._caller()
        return asdict(self.store.release_agent(agent, actor=caller.actor))

    async def set_workflow_status(
        self, status: WorkflowStatusInput, summary: str, run_id: str | None = None
    ) -> dict[str, bool]:
        caller = self._caller()
        workflow_status = WorkflowStatus(status)
        if workflow_status == WorkflowStatus.DONE:
            if not run_id:
                raise ValueError(
                    "done requires the run_id from get_state for the run being finished"
                )
            target = self.store.prepare_done(run_id)
            if target is not None:
                report = await self.gate.check(target.pr_url, target.approved_sha)
                if (
                    CALLER.get() is not None
                    and caller.session != self.store.activity.orchestrator_session
                ):
                    raise ConflictError("superseded by a newer orchestrator session")
                self.store.set_workflow_status(
                    workflow_status,
                    summary,
                    actor=caller.actor,
                    session=caller.session,
                    done=target,
                    report=report,
                )
        else:
            if run_id is not None:
                raise ValueError("run_id is only used for done")
            self.store.set_workflow_status(
                workflow_status, summary, actor=caller.actor, session=caller.session
            )
        return {"ok": True}

    async def log_decision(
        self, summary: str, rationale: str, key: str | None = None
    ) -> dict[str, int]:
        caller = self._caller()
        if key is None and summary.startswith("event:"):
            logger.warning(
                "log_decision summary starts with 'event:' but no key was passed; "
                'pass the checkpoint as key="event:<event-id>:<action>" '
                "for dedupe and retry"
            )
        return {
            "id": self.store.log_decision(
                summary, rationale, key=key, actor=caller.actor, session=caller.session
            )
        }

    async def ask_user(
        self,
        question: str,
        options: list[str] | None = None,
        waiting_on_task_id: str | None = None,
        waiting_on_agent: str | None = None,
    ) -> dict[str, int]:
        caller = self._caller()
        question_id = self.store.ask_user(
            question,
            options,
            actor=caller.actor,
            session=caller.session,
            waiting_on_task_id=waiting_on_task_id,
            waiting_on_agent=waiting_on_agent,
        )
        return {"question_id": question_id}

    async def withdraw_question(
        self,
        question_id: PositiveId,
        reason: str,
        event_id: PositiveId,
    ) -> dict[str, Any]:
        caller = self._caller()
        return self.store.withdraw_question(
            question_id, reason, event_id, actor=caller.actor, session=caller.session
        )
