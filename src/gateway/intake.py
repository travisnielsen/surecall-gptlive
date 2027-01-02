from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class DuplicateResult(StrEnum):
    UNKNOWN = "unknown"
    CLEAR = "clear"
    DUPLICATE = "duplicate"


@dataclass(frozen=True, slots=True)
class IntakeSnapshot:
    issue_revision: int
    description: str = field(repr=False)
    safety_question_sequence: int | None
    safety_answer_sequence: int | None
    safety_cleared: bool
    duplicate: DuplicateResult
    approved: bool
    review_sequence: int | None
    approval_sequence: int | None
    text_offer_sequence: int | None
    text_decision_sequence: int | None
    text_updates: bool | None
    escalated: bool
    revised: bool  # An earlier version of this description was already read back.


class IntakeDraft:
    """Local gates using trusted event ordering; this does not authorize an order."""

    def __init__(self, initial_revision: int = 0) -> None:
        if type(initial_revision) is not int or initial_revision < 0:
            raise ValueError("invalid initial issue revision")
        self._issue_revision = initial_revision
        self._description = ""
        self._safety_question_sequence: int | None = None
        self._safety_answer_sequence: int | None = None
        self._safety_cleared = False
        self._duplicate = DuplicateResult.UNKNOWN
        self._approved = False
        self._review_sequence: int | None = None
        self._approval_sequence: int | None = None
        self._text_offer_sequence: int | None = None
        self._text_decision_sequence: int | None = None
        self._text_updates: bool | None = None
        self._escalated = False
        self._reviewed_revision: int | None = None

    @property
    def snapshot(self) -> IntakeSnapshot:
        return IntakeSnapshot(
            issue_revision=self._issue_revision,
            description=self._description,
            safety_question_sequence=self._safety_question_sequence,
            safety_answer_sequence=self._safety_answer_sequence,
            safety_cleared=self._safety_cleared,
            duplicate=self._duplicate,
            approved=self._approved,
            review_sequence=self._review_sequence,
            approval_sequence=self._approval_sequence,
            text_offer_sequence=self._text_offer_sequence,
            text_decision_sequence=self._text_decision_sequence,
            text_updates=self._text_updates,
            escalated=self._escalated,
            revised=(
                self._reviewed_revision is not None
                and self._reviewed_revision < self._issue_revision
            ),
        )

    def _require_current(self, revision: int) -> None:
        if (
            self._escalated
            or type(revision) is not int
            or revision != self._issue_revision
            or revision < 1
        ):
            raise ValueError("issue is stale or escalation is latched")

    def update_description(self, description: str, *, preserve_safety: bool = False) -> int:
        if self._escalated:
            raise ValueError("escalation is latched")
        if not isinstance(description, str) or not description.strip() or len(description) > 512:
            raise ValueError("invalid issue description")
        if preserve_safety and not self._safety_cleared:
            raise ValueError("no prior safety clearance to preserve")
        self._issue_revision += 1
        self._description = description.strip()
        if not preserve_safety:
            self._safety_question_sequence = None
            self._safety_answer_sequence = None
            self._safety_cleared = False
        self._duplicate = DuplicateResult.UNKNOWN
        self._approved = False
        self._review_sequence = None
        self._approval_sequence = None
        self._text_offer_sequence = None
        self._text_decision_sequence = None
        self._text_updates = None
        return self._issue_revision

    def question_observed(self, revision: int, *, sequence: int) -> None:
        self._require_current(revision)
        if type(sequence) is not int or sequence < 0:
            raise ValueError("invalid question sequence")
        if self._safety_question_sequence is not None:
            if sequence == self._safety_question_sequence:
                return
            if sequence < self._safety_question_sequence:
                raise ValueError("stale question sequence")
        if any(
            previous is not None and sequence <= previous
            for previous in (
                self._safety_answer_sequence,
                self._review_sequence,
                self._approval_sequence,
                self._text_offer_sequence,
                self._text_decision_sequence,
            )
        ):
            raise ValueError("question must follow prior issue events")
        self._safety_question_sequence = sequence
        self._safety_answer_sequence = None
        self._safety_cleared = False
        self._review_sequence = None
        self._approval_sequence = None
        self._approved = False
        self._text_offer_sequence = None
        self._text_decision_sequence = None
        self._text_updates = None

    def answer_safety(self, revision: int, *, sequence: int, no_danger: bool) -> None:
        if type(no_danger) is not bool:
            raise ValueError("invalid safety answer")
        if not no_danger:
            self.report_hazard()
            return
        self._require_current(revision)
        if (
            type(sequence) is not int
            or self._safety_question_sequence is None
            or sequence <= self._safety_question_sequence
        ):
            raise ValueError("safety answer is not associated with the current question")
        if self._safety_answer_sequence is not None:
            if self._safety_answer_sequence == sequence:
                return
            raise ValueError("safety question was already answered")
        self._safety_cleared = True
        self._safety_answer_sequence = sequence

    def record_duplicate(self, revision: int, result: DuplicateResult) -> None:
        self._require_current(revision)
        if not isinstance(result, DuplicateResult):
            raise ValueError("invalid duplicate result")
        self._duplicate = result
        if result != DuplicateResult.CLEAR:
            self._review_sequence = None
            self._approval_sequence = None
            self._approved = False
            self._text_offer_sequence = None
            self._text_decision_sequence = None
            self._text_updates = None

    def note_readback(self, revision: int) -> None:
        """Remember a read-back was sent, even if its wording is never matched."""
        if self._reviewed_revision is None:
            self._reviewed_revision = revision

    def review_observed(self, revision: int, *, sequence: int) -> None:
        self._require_current(revision)
        if not self._safety_cleared or self._duplicate != DuplicateResult.CLEAR:
            raise ValueError("safety and duplicate checks must be clear before review")
        if (
            type(sequence) is not int
            or self._safety_answer_sequence is None
            or sequence <= self._safety_answer_sequence
        ):
            raise ValueError("invalid review sequence")
        if self._review_sequence is not None:
            if sequence == self._review_sequence:
                return
            if sequence < self._review_sequence:
                raise ValueError("stale review sequence")
        if any(
            previous is not None and sequence <= previous
            for previous in (
                self._approval_sequence,
                self._text_offer_sequence,
                self._text_decision_sequence,
            )
        ):
            raise ValueError("review must follow prior issue events")
        self._review_sequence = sequence
        self.note_readback(revision)
        self._approval_sequence = None
        self._approved = False
        self._text_offer_sequence = None
        self._text_decision_sequence = None
        self._text_updates = None

    def approve(self, revision: int, *, sequence: int) -> None:
        self._require_current(revision)
        if (
            not self._safety_cleared
            or self._duplicate != DuplicateResult.CLEAR
            or type(sequence) is not int
            or self._review_sequence is None
            or sequence <= self._review_sequence
        ):
            raise ValueError("approval must follow review of the current issue")
        if self._approval_sequence is not None:
            if sequence == self._approval_sequence:
                return
            if sequence < self._approval_sequence:
                raise ValueError("stale approval sequence")
        if any(
            previous is not None and sequence <= previous
            for previous in (self._text_offer_sequence, self._text_decision_sequence)
        ):
            raise ValueError("approval must follow prior issue events")
        self._approved = True
        self._approval_sequence = sequence
        self._text_offer_sequence = None
        self._text_decision_sequence = None
        self._text_updates = None

    def text_offer_observed(self, revision: int, *, sequence: int) -> None:
        self._require_current(revision)
        if (
            not self._approved
            or type(sequence) is not int
            or self._approval_sequence is None
            or sequence <= self._approval_sequence
        ):
            raise ValueError("current issue approval and a valid offer sequence are required")
        if self._text_offer_sequence is not None:
            if sequence == self._text_offer_sequence:
                return
            if sequence < self._text_offer_sequence:
                raise ValueError("stale text offer sequence")
        if self._text_decision_sequence is not None and sequence <= self._text_decision_sequence:
            raise ValueError("text offer must follow the previous decision")
        self._text_offer_sequence = sequence
        self._text_decision_sequence = None
        self._text_updates = None

    def choose_text_updates(self, revision: int, *, sequence: int, accept: bool) -> None:
        self._require_current(revision)
        if (
            type(accept) is not bool
            or not self._approved
            or type(sequence) is not int
            or self._text_offer_sequence is None
            or sequence <= self._text_offer_sequence
        ):
            raise ValueError("text preference must follow an offer for the current issue")
        if self._text_decision_sequence is not None:
            if sequence == self._text_decision_sequence and accept == self._text_updates:
                return
            if sequence <= self._text_decision_sequence:
                raise ValueError("stale or conflicting text preference")
        self._text_decision_sequence = sequence
        self._text_updates = accept

    def report_hazard(self) -> None:
        self._escalated = True
        self._safety_cleared = False
        self._approved = False
        self._review_sequence = None
        self._approval_sequence = None
        self._text_offer_sequence = None
        self._text_decision_sequence = None
        self._text_updates = None

    def locally_ready(self, revision: int) -> bool:
        return (
            not self._escalated
            and type(revision) is int
            and revision == self._issue_revision
            and revision > 0
            and self._safety_cleared
            and self._duplicate == DuplicateResult.CLEAR
            and self._approved
            and self._text_updates is not None
        )
