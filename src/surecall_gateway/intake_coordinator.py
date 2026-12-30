from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .call_context import CallContextSession, CreatedOrder
from .intake import DuplicateResult
from .observation_state import ObservationDisposition
from .order_matcher import OrderMatch, OrderMatcher, OrderMatchInput
from .workflow import CallWorkflow, WorkflowPhase, WorkflowSnapshot


class StaleIntakeResult(ValueError):
    """An intake result is no longer applicable to the current call."""


class IntakeAddressNotVerified(ValueError):
    """The caller's supplied address could not be verified."""


@dataclass(frozen=True, slots=True)
class BoundIssue:
    local_revision: int
    backend_revision: int


class IntakeCoordinator:
    """Synchronize local intake gates with the call-bound backend."""

    def __init__(
        self, workflow: CallWorkflow, context: CallContextSession, matcher: OrderMatcher
    ) -> None:
        self._workflow = workflow
        self._context = context
        self._matcher = matcher
        self._bound_issue: BoundIssue | None = None
        self._review: tuple[int, int, int] | None = None
        self._text_choice: tuple[int, int, int, bool] | None = None
        self._created: tuple[int, CreatedOrder] | None = None
        self._checkpoint_matcher: Callable[[OrderMatchInput], Awaitable[OrderMatch]] | None = None
        self.matched_order_ids: tuple[str, ...] = ()

    def set_checkpoint_matcher(
        self, matcher: Callable[[OrderMatchInput], Awaitable[OrderMatch]]
    ) -> None:
        self._checkpoint_matcher = matcher

    def _require(self, expected: WorkflowSnapshot) -> None:
        if (
            self._workflow.snapshot != expected
            or expected.phase is not WorkflowPhase.INTAKE
            or expected.disposition is not ObservationDisposition.CONTINUE
            or expected.pending is not None
            or not expected.address.ready
            or expected.intake.issue_revision < 1
            or not expected.intake.safety_cleared
        ):
            raise StaleIntakeResult("intake state is unavailable or stale")

    def _bound(self, expected: WorkflowSnapshot) -> BoundIssue:
        self._require(expected)
        if not self.is_bound(expected) or self._bound_issue is None:
            raise StaleIntakeResult("current issue has not been synchronized")
        return self._bound_issue

    def is_bound(self, expected: WorkflowSnapshot) -> bool:
        return (
            self._bound_issue is not None
            and self._bound_issue.local_revision == expected.intake.issue_revision
            and self._context.status_available
        )

    def review_recorded(self, expected: WorkflowSnapshot) -> bool:
        return self.is_bound(expected) and self._review == (
            expected.intake.issue_revision,
            expected.intake.review_sequence,
            expected.intake.approval_sequence,
        )

    def invalidate_safety(self) -> None:
        self._bound_issue = None
        self._review = None
        self._text_choice = None

    async def check_duplicates(self, expected: WorkflowSnapshot) -> DuplicateResult:
        self._require(expected)
        question = expected.intake.safety_question_sequence
        answer = expected.intake.safety_answer_sequence
        if question is None or answer is None:
            raise ValueError("safety evidence is unavailable")
        if self._created is not None:
            raise ValueError("a prior order has already been confirmed")
        self._bound_issue = None
        self._review = None
        self._text_choice = None
        await self._context.open()
        self._require(expected)
        address = expected.address
        if self._checkpoint_matcher is not None and self._context.status_available:
            verified = True
        else:
            verified = await self._context.verify_address(
                street_number=address.street_number,
                street_name=address.street_name,
                city=address.city,
            )
        self._require(expected)
        if not verified:
            raise IntakeAddressNotVerified("caller address could not be verified")
        issue = await self._context.set_issue(expected.intake.description)
        self._require(expected)
        await self._context.safety_event(issue, question, clearance=False)
        self._require(expected)
        await self._context.safety_event(issue, answer, clearance=True)
        self._require(expected)
        snapshot = await self._context.duplicate_snapshot(issue)
        self._require(expected)
        match = await (self._checkpoint_matcher or self._matcher.match)(
            OrderMatchInput(
                expected.call_id, "duplicate", expected.intake.description, snapshot.orders
            )
        )
        self._require(expected)
        duplicate = {
            "match": DuplicateResult.DUPLICATE,
            "no_match": DuplicateResult.CLEAR,
            "ambiguous": DuplicateResult.UNKNOWN,
        }[match.outcome]
        await self._context.duplicate_result(issue, snapshot.snapshot_id, duplicate.value)
        self._require(expected)
        self.matched_order_ids = tuple(match.matched_order_ids)
        self._bound_issue = BoundIssue(expected.intake.issue_revision, issue)
        await self._workflow.record_duplicate(expected.revision, duplicate)
        return duplicate

    async def record_review(self, expected: WorkflowSnapshot) -> None:
        issue = self._bound(expected)
        review, approval = expected.intake.review_sequence, expected.intake.approval_sequence
        if (
            expected.intake.duplicate is not DuplicateResult.CLEAR
            or review is None
            or approval is None
        ):
            raise ValueError("current issue review is incomplete")
        key = (issue.local_revision, review, approval)
        if self._review == key:
            return
        await self._context.review(issue.backend_revision, review, approval)
        self._review = key
        self._require(expected)

    async def record_text_choice(self, expected: WorkflowSnapshot) -> None:
        issue = self._bound(expected)
        review, approval = expected.intake.review_sequence, expected.intake.approval_sequence
        offer, decision = (
            expected.intake.text_offer_sequence,
            expected.intake.text_decision_sequence,
        )
        accept = expected.intake.text_updates
        if (
            review is None or approval is None or offer is None or decision is None
            or accept is None or self._review != (issue.local_revision, review, approval)
        ):
            raise ValueError("current text decision is incomplete")
        key = (issue.local_revision, offer, decision, accept)
        if self._text_choice == key:
            return
        await self._context.text_choice(issue.backend_revision, offer, decision, accept)
        self._text_choice = key
        self._require(expected)

    async def create(self, expected: WorkflowSnapshot) -> CreatedOrder:
        issue = self._bound(expected)
        offer, decision = (
            expected.intake.text_offer_sequence,
            expected.intake.text_decision_sequence,
        )
        accept = expected.intake.text_updates
        if (
            offer is None or decision is None or accept is None
            or self._text_choice != (issue.local_revision, offer, decision, accept)
        ):
            raise ValueError("current text decision is not recorded")
        if self._created is None:
            result = await self._context.create_order(issue.backend_revision)
            self._created = (issue.local_revision, result)
        if self._created[0] != issue.local_revision:
            raise ValueError("confirmed order belongs to a different issue")
        self._require(expected)
        return self._created[1]
