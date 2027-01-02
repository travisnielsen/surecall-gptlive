from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum

from .address_facts import AddressCandidate, collect_address
from .calls import Call
from .intake import DuplicateResult, IntakeDraft, IntakeSnapshot
from .observation_fence import ObservationRevision
from .observation_state import ObservationDisposition, ObservationState, ObservedTurn
from .spoken_evidence import QuestionEvidence


def _requested_intent(turn: ObservedTurn) -> str | None:
    """The new request in a turn, ignoring intent carried over into a grounded finish."""
    observation = turn.observation
    if (
        observation.close_decision == "finish" and turn.close_basis is not None
        and observation.issue_description is None
    ):
        return None
    return observation.intent


class WorkflowPhase(StrEnum):
    RESOLVE_INTENT = "resolve_intent"
    INTAKE = "intake"
    STATUS = "status"
    CALL_CLOSE = "call_close"
    HANDOFF = "handoff"
    TRANSFERRING = "transferring"
    FINISHING = "finishing"
    CLOSED = "closed"


class OperationKind(StrEnum):
    CALL_CONTEXT = "call_context"
    ADDRESS = "address"
    DUPLICATE = "duplicate"
    STATUS = "status"
    CREATE = "create"


@dataclass(frozen=True, slots=True)
class PendingOperation:
    operation_id: str = field(repr=False)
    kind: OperationKind
    revision: ObservationRevision


@dataclass(frozen=True, slots=True)
class WorkflowSnapshot:
    call_id: str = field(repr=False)
    phase: WorkflowPhase
    revision: ObservationRevision
    disposition: ObservationDisposition
    change_number: int
    off_topic_streak: int
    pending: PendingOperation | None = field(repr=False)
    intake: IntakeSnapshot = field(repr=False)
    address: AddressCandidate = field(repr=False)
    request_start: int = 0
    close_question_sequence: int | None = None
    handoff_question_sequence: int | None = None
    close_started_revision: int | None = None


class CallWorkflow:
    """Local routing state; backend operations still require independent authorization."""

    def __init__(
        self,
        call: Call,
        observations: ObservationState,
        *,
        on_hazard: Callable[[], None] | None = None,
    ) -> None:
        if (
            not call.connection_id
            or call.closed.is_set()
            or not observations.belongs_to(call.diagnostic_id)
        ):
            raise ValueError("workflow requires an active provider call connection")
        self._call = call
        self._observations = observations
        self._phase = WorkflowPhase.RESOLVE_INTENT
        self._used_intent_turns: set[str] = set()
        self._pending: PendingOperation | None = None
        self._intake = IntakeDraft()
        self._on_hazard = on_hazard
        self._request_start = 0
        self._close_question_sequence: int | None = None
        self._close_question_revision: int | None = None
        self._close_started_revision: int | None = None
        self._handoff_question_sequence: int | None = None
        self._handoff_question_revision: int | None = None
        self._finish_revision: int | None = None
        observations.set_workflow_handlers(self._hazard, self._close)

    def _hazard(self) -> None:
        self._intake.report_hazard()
        if self._on_hazard is not None:
            self._on_hazard()

    def _close(self) -> None:
        self._phase = WorkflowPhase.CLOSED
        self._used_intent_turns.clear()
        self._pending = None
        self._intake = IntakeDraft()
        self._on_hazard = None
        self._close_question_sequence = None
        self._close_question_revision = None
        self._close_started_revision = None
        self._handoff_question_sequence = None
        self._handoff_question_revision = None
        self._finish_revision = None

    @property
    def snapshot(self) -> WorkflowSnapshot:
        return WorkflowSnapshot(
            self._call.diagnostic_id,
            self._phase,
            self._observations.revision(),
            (
                ObservationDisposition.CLOSED
                if self._call.closed.is_set()
                else self._observations.disposition
            ),
            self._observations.change_number,
            self._observations.off_topic_streak,
            self._pending,
            self._intake.snapshot,
            collect_address(self._observations.turns),
            self._request_start,
            self._close_question_sequence,
            self._handoff_question_sequence,
            self._close_started_revision,
        )

    async def request_handoff(self, expected: ObservationRevision) -> None:
        def request() -> None:
            if (
                self._call.closed.is_set()
                or self._phase
                not in {WorkflowPhase.RESOLVE_INTENT, WorkflowPhase.INTAKE, WorkflowPhase.STATUS}
                or self._pending is not None
                or self._observations.pending_clarifications
            ):
                raise ValueError("handoff offer is unavailable")
            self._phase = WorkflowPhase.HANDOFF
            self._handoff_question_sequence = None
            self._handoff_question_revision = None

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, request
        )

    async def record_handoff_prompt(self, expected: ObservationRevision, end_ms: int) -> None:
        def record() -> None:
            if (
                self._call.closed.is_set()
                or self._phase is not WorkflowPhase.HANDOFF
                or self._pending is not None
                or self._observations.pending_clarifications
                or self._handoff_question_sequence is not None
                or type(end_ms) is not int
                or end_ms < 0
            ):
                raise ValueError("handoff prompt is unavailable or stale")
            self._handoff_question_sequence = end_ms
            self._handoff_question_revision = expected.workflow_revision + 1

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, record
        )

    async def accept_handoff_answer(self, expected: ObservationRevision, turn_id: str) -> None:
        def accept() -> None:
            if (
                self._call.closed.is_set()
                or self._phase is not WorkflowPhase.HANDOFF
                or self._pending is not None
                or self._observations.pending_clarifications
                or self._handoff_question_sequence is None
                or self._handoff_question_revision is None
            ):
                raise ValueError("handoff answer is unavailable")
            turn = next(
                (item for item in self._observations.turns if item.turn_id == turn_id), None
            )
            assessment = turn.observation.question_assessment if turn is not None else None
            observer_question = (
                assessment is not None and assessment.complete and assessment.kind == "handoff"
                and bool(turn.question_event_ids) and turn.question_end_ms is not None
            ) if turn is not None else False
            question_sequence = (
                turn.question_end_ms if observer_question and turn is not None
                else self._handoff_question_sequence
            )
            question_revision = (
                turn.revision.workflow_revision if observer_question and turn is not None
                else self._handoff_question_revision
            )
            if (
                turn is None
                or turn.uncertain
                or turn.start_ms is None
                or question_sequence is None or question_revision is None
                or turn.start_ms <= question_sequence
                or turn.revision.workflow_revision < question_revision
                or turn.revision.issue_revision != expected.issue_revision
                or turn.observation.close_decision not in {"continue", "finish"}
            ):
                raise ValueError("handoff answer is ambiguous or stale")
            self._phase = (
                WorkflowPhase.TRANSFERRING
                if turn.observation.close_decision == "continue"
                else WorkflowPhase.FINISHING
            )
            self._finish_revision = (
                expected.workflow_revision + 1 if self._phase is WorkflowPhase.FINISHING else None
            )
            self._handoff_question_sequence = None
            self._handoff_question_revision = None

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, accept
        )

    async def begin_close(self, expected: ObservationRevision) -> None:
        def begin() -> None:
            if (
                self._call.closed.is_set()
                or self._phase not in {WorkflowPhase.INTAKE, WorkflowPhase.STATUS}
                or self._pending is not None
                or self._observations.pending_clarifications
            ):
                raise ValueError("call cannot enter closing")
            self._phase = WorkflowPhase.CALL_CLOSE
            self._close_started_revision = expected.workflow_revision + 1
            self._close_question_sequence = None
            self._close_question_revision = None
            self._finish_revision = None

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, begin
        )

    async def resume_interrupted_close(self, expected: ObservationRevision) -> None:
        def resume() -> None:
            if (
                self._call.closed.is_set()
                or self._phase is not WorkflowPhase.FINISHING
                or self._pending is not None
                or self._observations.pending_clarifications
            ):
                raise ValueError("interrupted closing is unavailable")
            turns = self._observations.turns
            first_request = next(
                (
                    index
                    for index, turn in enumerate(turns)
                    if self._finish_revision is not None
                    and turn.revision.workflow_revision >= self._finish_revision
                    and not turn.uncertain
                    and _requested_intent(turn) is not None
                ),
                None,
            )
            if first_request is None:
                self._phase = WorkflowPhase.CALL_CLOSE
                self._close_started_revision = expected.workflow_revision + 1
            else:
                self._phase = WorkflowPhase.RESOLVE_INTENT
                self._request_start = first_request
                self._intake = IntakeDraft(expected.issue_revision)
            self._close_question_sequence = None
            self._close_question_revision = None
            self._finish_revision = None

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, resume
        )

    async def record_close_prompt(self, expected: ObservationRevision, end_ms: int) -> None:
        def record() -> None:
            if (
                self._call.closed.is_set()
                or self._phase is not WorkflowPhase.CALL_CLOSE
                or self._pending is not None
                or self._observations.pending_clarifications
                or self._close_question_sequence is not None
                or type(end_ms) is not int
                or end_ms < 0
            ):
                raise ValueError("closing prompt is unavailable or stale")
            self._close_question_sequence = end_ms
            self._close_question_revision = expected.workflow_revision + 1

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, record
        )

    async def accept_close_answer(self, expected: ObservationRevision, turn_id: str) -> None:
        def accept() -> None:
            if (
                self._call.closed.is_set()
                or self._phase is not WorkflowPhase.CALL_CLOSE
                or self._pending is not None
                or self._observations.pending_clarifications
            ):
                raise ValueError("closing answer is unavailable")
            turns = self._observations.turns
            index = next((i for i, turn in enumerate(turns) if turn.turn_id == turn_id), None)
            if index is None:
                raise ValueError("closing answer is unavailable")
            turn = turns[index]
            assessment = turn.observation.question_assessment
            observer_question = (
                bool(turn.question_event_ids) and turn.question_end_ms is not None
                and (turn.close_basis == "question" or (
                    assessment is not None and assessment.complete and assessment.kind == "close"
                ))
            )
            explicit = (
                turn.close_basis == "explicit"
                and self._close_started_revision is not None
                and turn.revision.workflow_revision >= self._close_started_revision
            )
            requested = _requested_intent(turn)
            new_request = (
                requested is not None and self._close_started_revision is not None
                and turn.revision.workflow_revision >= self._close_started_revision
            )
            question_sequence = (
                turn.question_end_ms if observer_question else self._close_question_sequence
            )
            question_revision = (
                turn.revision.workflow_revision
                if observer_question else self._close_question_revision
            )
            if (
                turn.uncertain
                or turn.start_ms is None
                or (not explicit and not new_request and (
                    question_sequence is None or question_revision is None
                    or turn.start_ms <= question_sequence
                    or turn.revision.workflow_revision < question_revision
                ))
                or turn.revision.issue_revision != expected.issue_revision
                or (
                    turn.observation.close_decision not in {"finish", "continue"}
                    and turn.observation.intent is None
                )
            ):
                raise ValueError("closing answer is ambiguous or stale")
            if requested is not None or turn.observation.close_decision == "continue":
                self._phase = WorkflowPhase.RESOLVE_INTENT
                self._request_start = index if requested is not None else index + 1
                self._intake = IntakeDraft(expected.issue_revision)
            else:
                self._phase = WorkflowPhase.FINISHING
                self._finish_revision = expected.workflow_revision + 1
            self._close_question_sequence = None
            self._close_question_revision = None

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, accept
        )

    async def select_intent(self, expected: ObservationRevision, turn_id: str) -> None:
        def select() -> None:
            if self._call.closed.is_set():
                raise ValueError("call is closed")
            if self._phase is not WorkflowPhase.RESOLVE_INTENT:
                raise ValueError("workflow is not resolving an intent")
            if self._pending is not None:
                raise ValueError("workflow operation is pending")
            if self._observations.pending_clarifications:
                raise ValueError("caller observations require clarification")
            if turn_id in self._used_intent_turns:
                raise ValueError("intent observation was already used")
            turn = next(
                (
                    item
                    for item in self._observations.turns[self._request_start :]
                    if item.turn_id == turn_id
                ),
                None,
            )
            if turn is None or turn.uncertain or turn.observation.intent is None:
                raise ValueError("intent observation is unavailable or ambiguous")
            self._phase = (
                WorkflowPhase.INTAKE
                if turn.observation.intent == "new_issue"
                else WorkflowPhase.STATUS
            )
            self._used_intent_turns.add(turn_id)

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, select
        )

    async def set_issue_description(
        self, expected: ObservationRevision, description: str, *,
        safety_assessment_turn_id: str | None = None,
    ) -> None:
        """Replace a proposed draft; no order is authorized by this operation."""

        def update() -> None:
            if self._call.closed.is_set() or self._phase is not WorkflowPhase.INTAKE:
                raise ValueError("call is closed or not in intake")
            if self._pending is not None or self._observations.pending_clarifications:
                raise ValueError("workflow operation or clarification is pending")
            if self._intake.snapshot.issue_revision != expected.issue_revision:
                raise ValueError("issue revision is inconsistent")
            preserve_safety = False
            if safety_assessment_turn_id is not None:
                turn = next(
                    (item for item in self._observations.turns[self._request_start :]
                     if item.turn_id == safety_assessment_turn_id),
                    None,
                )
                if (
                    turn is None or turn.uncertain or turn.revision != expected
                    or turn.observation.issue_description != description
                ):
                    raise ValueError("issue safety assessment is unavailable or stale")
                preserve_safety = (
                    self._intake.snapshot.safety_cleared
                    and turn.observation.safety_recheck_required is False
                    and bool(turn.observation.safety_recheck_evidence)
                    and turn.observation.safety != "danger"
                )
            self._intake.update_description(description, preserve_safety=preserve_safety)

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision + 1, update
        )

    async def record_safety_question(
        self, expected: ObservationRevision, evidence: QuestionEvidence
    ) -> None:
        def record() -> None:
            if (
                self._call.closed.is_set()
                or self._phase is not WorkflowPhase.INTAKE
                or self._pending is not None
                or self._observations.pending_clarifications
                or evidence.call_id != self._call.diagnostic_id
                or evidence.issue_revision != expected.issue_revision
                or not evidence.event_ids
            ):
                raise ValueError("safety question evidence is unavailable or stale")
            self._intake.question_observed(expected.issue_revision, sequence=evidence.end_ms)

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, record
        )

    async def record_safety_answer(self, expected: ObservationRevision, turn_id: str) -> None:
        def record() -> None:
            if (
                self._call.closed.is_set()
                or self._phase is not WorkflowPhase.INTAKE
                or self._pending is not None
                or self._observations.pending_clarifications
            ):
                raise ValueError("safety answer is unavailable")
            turn = next(
                (item for item in self._observations.turns if item.turn_id == turn_id), None
            )
            if (
                turn is None
                or turn.uncertain
                or turn.revision.issue_revision != expected.issue_revision
                or turn.observation.safety != "no_danger"
                or not turn.observation.safety_evidence
                or turn.start_ms is None
            ):
                raise ValueError("safety answer is unavailable or stale")
            self._intake.answer_safety(
                expected.issue_revision, sequence=turn.start_ms, no_danger=True
            )

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, record
        )

    def _require_intake(self) -> None:
        if (
            self._call.closed.is_set()
            or self._phase is not WorkflowPhase.INTAKE
            or self._pending is not None
            or self._observations.pending_clarifications
        ):
            raise ValueError("intake operation is unavailable")

    def _require_prompt(self, expected: ObservationRevision, evidence: QuestionEvidence) -> None:
        self._require_intake()
        if (
            evidence.call_id != self._call.diagnostic_id
            or evidence.issue_revision != expected.issue_revision
            or not evidence.event_ids
        ):
            raise ValueError("intake prompt evidence is unavailable or stale")

    async def record_duplicate(
        self, expected: ObservationRevision, result: DuplicateResult
    ) -> None:
        def record() -> None:
            self._require_intake()
            self._intake.record_duplicate(expected.issue_revision, result)

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, record
        )

    async def show_existing_order(self, expected: ObservationRevision) -> None:
        """Leave intake for the status flow when an open order already covers the issue."""

        def show() -> None:
            self._require_intake()
            if self._intake.snapshot.duplicate is not DuplicateResult.DUPLICATE:
                raise ValueError("no existing order covers this issue")
            self._phase = WorkflowPhase.STATUS

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, show
        )

    def note_readback(self, revision: int) -> None:
        self._intake.note_readback(revision)

    async def record_review_prompt(
        self, expected: ObservationRevision, evidence: QuestionEvidence
    ) -> None:
        def record() -> None:
            self._require_prompt(expected, evidence)
            self._intake.review_observed(expected.issue_revision, sequence=evidence.end_ms)

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, record
        )

    async def record_updated_review(
        self, expected: ObservationRevision, evidence: QuestionEvidence
    ) -> None:
        """Record a read-back of a revised description that also offered text updates.

        The caller was not asked to approve it; moving on is approval unless they correct it.
        """
        def record() -> None:
            self._require_prompt(expected, evidence)
            revision, end = expected.issue_revision, evidence.end_ms
            self._intake.review_observed(revision, sequence=end - 2)
            self._intake.approve(revision, sequence=end - 1)
            self._intake.text_offer_observed(revision, sequence=end)

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, record
        )

    async def record_review_approval(self, expected: ObservationRevision, turn_id: str) -> None:
        def record() -> None:
            self._require_intake()
            turn = next(
                (item for item in self._observations.turns if item.turn_id == turn_id), None
            )
            if (
                turn is None
                or turn.uncertain
                or turn.revision.issue_revision != expected.issue_revision
                or turn.observation.review_decision != "approve"
                or turn.start_ms is None
            ):
                raise ValueError("issue approval is unavailable or stale")
            self._intake.approve(expected.issue_revision, sequence=turn.start_ms)

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, record
        )

    async def record_text_offer(
        self, expected: ObservationRevision, evidence: QuestionEvidence
    ) -> None:
        def record() -> None:
            self._require_prompt(expected, evidence)
            self._intake.text_offer_observed(expected.issue_revision, sequence=evidence.end_ms)

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, record
        )

    async def record_text_choice(self, expected: ObservationRevision, turn_id: str) -> None:
        def record() -> None:
            self._require_intake()
            turn = next(
                (item for item in self._observations.turns if item.turn_id == turn_id), None
            )
            if (
                turn is None
                or turn.uncertain
                or turn.revision.issue_revision != expected.issue_revision
                or turn.observation.sms_decision not in {"accept", "decline"}
                or turn.start_ms is None
            ):
                raise ValueError("text choice is unavailable or stale")
            self._intake.choose_text_updates(
                expected.issue_revision,
                sequence=turn.start_ms,
                accept=turn.observation.sms_decision == "accept",
            )

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, record
        )

    async def track_operation(
        self, expected: ObservationRevision, kind: OperationKind
    ) -> PendingOperation:
        """Track an operation without authorizing or submitting it."""
        if not isinstance(kind, OperationKind):
            raise ValueError("invalid operation kind")
        revision = ObservationRevision(
            expected.generation, expected.workflow_revision + 1, expected.issue_revision
        )
        operation = PendingOperation(secrets.token_urlsafe(24), kind, revision)

        def track() -> None:
            if self._call.closed.is_set() or self._observations.pending_clarifications:
                raise ValueError("call is closed or observations require clarification")
            if self._pending is not None:
                raise ValueError("workflow operation is already pending")
            self._pending = operation

        await self._observations.transition(
            expected, revision.workflow_revision, revision.issue_revision, track
        )
        return operation

    async def finish_operation(self, operation: PendingOperation) -> None:
        """Finish tracking only; this does not authorize or publish a result."""

        def finish() -> None:
            if self._call.closed.is_set() or self._pending != operation:
                raise ValueError("operation is not pending for this active call")
            if self._observations.pending_clarifications:
                raise ValueError("caller observations require clarification")
            self._pending = None

        revision = operation.revision
        await self._observations.transition(
            revision, revision.workflow_revision + 1, revision.issue_revision, finish
        )

    async def abandon_operation(
        self, expected: ObservationRevision, operation: PendingOperation
    ) -> None:
        """Stop tracking a stale operation without assuming its remote outcome."""

        def abandon() -> None:
            if self._call.closed.is_set() or self._pending != operation:
                raise ValueError("operation is not pending for this active call")
            self._pending = None

        await self._observations.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, abandon
        )
