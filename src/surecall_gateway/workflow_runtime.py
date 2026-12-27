from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from math import isfinite
from typing import Any
from uuid import uuid4

import httpx

from .call_context import CallContextSession, OpenOrder
from .calls import Call
from .delegation import WorkflowDelegation
from .intake import DuplicateResult
from .intake_coordinator import (
    IntakeAddressNotVerified,
    IntakeCoordinator,
    StaleIntakeResult,
)
from .live_directives import Directive, LiveDirectives
from .media import GuardedSend
from .observation_dispatch import ObservationInterpreter
from .observation_state import CallObservation, ObservationDisposition
from .order_matcher import OrderMatcher, OrderMatchInput
from .semantic import ExpectedAnswer, SemanticInferenceError
from .spoken_evidence import (
    NORMAL_GOODBYE,
    OFF_TOPIC_GOODBYE,
    TEXT_UPDATES_QUESTION,
    TRANSFER_FAILURE,
    ClosingQuestionEvidence,
    HandoffQuestionEvidence,
    IntakePromptEvidence,
    IssueClarificationEvidence,
    SafetyQuestionEvidence,
    TerminalPromptEvidence,
    TransferAnnouncementEvidence,
    issue_review_prompt,
)
from .workflow import CallWorkflow, WorkflowPhase, WorkflowSnapshot

WorkflowAction = Callable[[WorkflowSnapshot], Awaitable[bool | None]]
logger = logging.getLogger(__name__)


class StaleWorkflowResult(ValueError):
    """A result can no longer be used for the current caller input."""


class AddressVerificationFailed(ValueError):
    """The supplied address did not verify for this call."""


class StatusSelectionRequired(ValueError):
    """Multiple orders need an unambiguous caller selection."""

    def __init__(self, orders: tuple[OpenOrder, ...]) -> None:
        super().__init__("caller must select an order")
        self.orders = orders


class WorkflowRuntime:
    """Local workflow driver; callers must supply actual provider call actions."""

    def __init__(
        self,
        call: Call,
        interpreter: ObservationInterpreter,
        send: GuardedSend,
        *,
        on_hazard: WorkflowAction,
        on_off_topic_close: WorkflowAction,
        settle_seconds: float = 0.75,
        contextual_answers: bool = False,
        call_context: CallContextSession | None = None,
        automatic_status: bool = False,
        order_matcher: OrderMatcher | None = None,
        automatic_intake: bool = False,
        on_normal_close: WorkflowAction | None = None,
        on_requested_transfer: WorkflowAction | None = None,
        unmatched_handoff: bool = False,
        safety_fallback_seconds: float | None = None,
    ) -> None:
        self.observer = CallObservation(
            call.diagnostic_id,
            1,
            interpreter,
            expected_answer=self._expected_answer if contextual_answers else None,
            settle_seconds=settle_seconds,
        )
        if call_context is not None and not call_context.belongs_to(call):
            raise ValueError("call context does not belong to this call")
        if automatic_status and call_context is None:
            raise ValueError("automatic status requires a bound call context")
        if automatic_intake and (call_context is None or order_matcher is None):
            raise ValueError("automatic intake requires a call context and order matcher")
        if unmatched_handoff and (
            call_context is not None or on_normal_close is None or on_requested_transfer is None
        ):
            raise ValueError("unmatched handoff requires both call-control actions")
        if safety_fallback_seconds is not None and (
            not isfinite(safety_fallback_seconds)
            or safety_fallback_seconds <= 0
            or on_requested_transfer is None
        ):
            raise ValueError("safety fallback requires a positive deadline and transfer action")
        self._safety_fallback_seconds = safety_fallback_seconds
        self._automatic_status = automatic_status
        self._order_matcher = order_matcher
        self._call_context = call_context
        self._address_changed = asyncio.Event()
        self._status_lock = asyncio.Lock()
        if call_context is not None:
            self.observer.state.set_address_handler(self._invalidate_address)
        self.workflow = CallWorkflow(
            call,
            self.observer.state,
            on_hazard=call_context.mark_hazard if call_context is not None else None,
        )
        self._intake_coordinator = (
            IntakeCoordinator(self.workflow, call_context, order_matcher)
            if automatic_intake and call_context is not None and order_matcher is not None
            else None
        )
        self.observer.state.set_overlap_handler(self._invalidate_overlapped_safety)
        self._directives = LiveDirectives(self.workflow, send)
        self.delegation = WorkflowDelegation(self.workflow, send)
        self._on_hazard = on_hazard
        self._on_off_topic_close = on_off_topic_close
        self._on_normal_close = on_normal_close
        self._on_requested_transfer = on_requested_transfer
        self._unmatched_handoff = unmatched_handoff
        self._question_tracker = SafetyQuestionEvidence(call.diagnostic_id)
        self._question_pending: tuple[str, WorkflowSnapshot] | None = None
        self._question_armed = False
        self._issue_conflicted = False
        self._issue_handled_turns: set[str] = set()
        self._clarification_tracker = IssueClarificationEvidence()
        self._clarification_pending: tuple[str, WorkflowSnapshot] | None = None
        self._clarification_armed = False
        self._clarification_after_ms: int | None = None
        self._intake_prompt_pending: (
            tuple[str, WorkflowSnapshot, Directive, IntakePromptEvidence] | None
        ) = None
        self._intake_prompt_armed: (
            tuple[WorkflowSnapshot, Directive, IntakePromptEvidence] | None
        ) = None
        self._close_tracker = ClosingQuestionEvidence()
        self._close_pending: tuple[str, WorkflowSnapshot] | None = None
        self._close_armed = False
        self._handoff_tracker = HandoffQuestionEvidence()
        self._handoff_pending: tuple[str, WorkflowSnapshot] | None = None
        self._handoff_armed = False
        self._terminal_pending: tuple[str, WorkflowSnapshot, TerminalPromptEvidence] | None = None
        self._terminal_armed: tuple[WorkflowSnapshot, TerminalPromptEvidence] | None = None
        self._terminal_observed = asyncio.Event()
        self.terminal_end_ms: int | None = None
        self._terminal_active = False
        self._announcement_tracker = TransferAnnouncementEvidence()
        self._announcement_pending: tuple[str, WorkflowSnapshot] | None = None
        self._announcement_armed = False
        self._announcement_active = False
        self._announcement_observed = asyncio.Event()
        self.announcement_end_ms: int | None = None
        self._live_events: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)

    def _expected_answer(self) -> ExpectedAnswer | None:
        snapshot = self.workflow.snapshot
        if snapshot.disposition is not ObservationDisposition.CONTINUE:
            return None
        if snapshot.phase is WorkflowPhase.RESOLVE_INTENT:
            return "intent"
        if (
            snapshot.phase is WorkflowPhase.CALL_CLOSE
            and snapshot.close_question_sequence is not None
        ):
            return "close"
        if (
            snapshot.phase is WorkflowPhase.HANDOFF
            and snapshot.handoff_question_sequence is not None
        ):
            return "handoff"
        if (
            snapshot.phase is WorkflowPhase.INTAKE
            and snapshot.intake.safety_question_sequence is not None
            and not snapshot.intake.safety_cleared
        ):
            return "safety"
        if snapshot.phase is WorkflowPhase.INTAKE:
            if snapshot.intake.review_sequence is not None and not snapshot.intake.approved:
                return "review"
            if (
                snapshot.intake.text_offer_sequence is not None
                and snapshot.intake.text_updates is None
            ):
                return "sms"
        return None

    def feed(self, event: dict[str, Any]) -> None:
        self.observer.feed(event)

    def _reset_for_new_request(self) -> None:
        self._issue_conflicted = False
        self._issue_handled_turns.clear()
        if self._intake_coordinator is not None:
            if self._call_context is None or self._order_matcher is None:
                raise RuntimeError("intake dependencies are unavailable")
            self._intake_coordinator = IntakeCoordinator(
                self.workflow, self._call_context, self._order_matcher
            )

    def _invalidate_address(self) -> None:
        if self._call_context is None:
            raise RuntimeError("call context is unavailable")
        self._call_context.invalidate_address()
        self._address_changed.set()

    def _invalidate_overlapped_safety(self, turn_id: str) -> None:
        if self.workflow.invalidate_overlapped_safety(turn_id) and self._intake_coordinator:
            self._intake_coordinator.invalidate_safety()

    async def lookup_status(self, expected: WorkflowSnapshot) -> tuple[OpenOrder, ...]:
        context = self._call_context
        if context is None:
            raise ValueError("call context is unavailable")
        async with self._status_lock:
            self._require_status_snapshot(expected)
            await context.open()
            self._require_status_snapshot(expected)
            address = expected.address
            try:
                verified = await context.verify_address(
                    street_number=address.street_number,
                    street_name=address.street_name,
                    city=address.city,
                )
            except ValueError as error:
                if self.workflow.snapshot != expected:
                    raise StaleWorkflowResult("call changed during address verification") from error
                raise
            if self.workflow.snapshot != expected:
                self._invalidate_address()
                raise StaleWorkflowResult("call changed during address verification")
            if not verified:
                raise AddressVerificationFailed("caller address could not be verified")
            try:
                orders = await context.open_orders()
            except ValueError as error:
                if self.workflow.snapshot != expected:
                    raise StaleWorkflowResult("call changed during status lookup") from error
                raise
            self._require_status_snapshot(expected)
            return orders

    async def selected_status(self, expected: WorkflowSnapshot) -> OpenOrder | None:
        orders = await self.lookup_status(expected)
        if not orders:
            return None
        selected = next(
            (
                turn.observation.order_selection
                for turn in reversed(self.observer.state.turns[expected.request_start :])
                if not turn.uncertain and turn.observation.order_selection is not None
            ),
            None,
        )
        if len(orders) == 1 and selected is None:
            return orders[0]
        if selected is not None and 1 <= len(selected.strip()) <= 100:
            matching = tuple(
                order
                for order in orders
                if order.order_id.casefold() == selected.strip().casefold()
            )
            if len(matching) == 1:
                return matching[0]
            if self._order_matcher is not None:
                match = await self._order_matcher.match(
                    OrderMatchInput(expected.call_id, "selection", selected.strip(), orders)
                )
                self._require_status_snapshot(expected)
                if self._call_context is None or not self._call_context.status_available:
                    raise StaleWorkflowResult("address verification changed during selection")
                if match.outcome == "match" and len(match.matched_order_ids) == 1:
                    matched = next(
                        (order for order in orders if order.order_id == match.matched_order_ids[0]),
                        None,
                    )
                    if matched is not None:
                        return matched
        raise StatusSelectionRequired(orders)

    async def present_status(self, expected: WorkflowSnapshot) -> bool:
        sent, _ = await self._present_status(expected)
        return sent

    async def _present_status(self, expected: WorkflowSnapshot) -> tuple[bool, bool]:
        context = self._call_context
        if context is None:
            raise ValueError("call context is unavailable")
        try:
            selected = await self.selected_status(expected)
        except StatusSelectionRequired as error:
            return (
                await self._directives.status(
                    expected, allowed=lambda: context.status_available, choices=error.orders
                ),
                False,
            )
        return (
            await self._directives.status(
                expected, allowed=lambda: context.status_available, order=selected
            ),
            True,
        )

    def _require_status_snapshot(self, expected: WorkflowSnapshot) -> None:
        if (
            self.workflow.snapshot != expected
            or expected.phase is not WorkflowPhase.STATUS
            or expected.disposition is not ObservationDisposition.CONTINUE
            or expected.pending is not None
            or not expected.address.ready
        ):
            raise StaleWorkflowResult("status request is unavailable or stale")

    def feed_output(self, event: dict[str, Any]) -> None:
        if event.get("type") not in {
            "session.thinking.appended",
            "session.output_transcript.delta",
        }:
            raise ValueError("unexpected workflow output event")
        if (
            self._question_pending is None
            and not self._question_armed
            and self._announcement_pending is None
            and not self._announcement_armed
            and self._clarification_pending is None
            and not self._clarification_armed
            and self._intake_prompt_pending is None
            and self._intake_prompt_armed is None
            and self._close_pending is None
            and not self._close_armed
            and self._handoff_pending is None
            and not self._handoff_armed
            and self._terminal_pending is None
            and self._terminal_armed is None
        ):
            return
        try:
            self._live_events.put_nowait(event)
        except asyncio.QueueFull:
            raise RuntimeError("workflow output event backlog is full") from None

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            group.create_task(self.observer.run())
            group.create_task(self._drive())
            group.create_task(self._watch_hazards())
            group.create_task(self._observe_output())
            if self._safety_fallback_seconds is not None:
                group.create_task(self._watch_safety_fallback(self._safety_fallback_seconds))
            if self._call_context is not None:
                group.create_task(self._revoke_changed_addresses())

    async def _revoke_changed_addresses(self) -> None:
        context = self._call_context
        if context is None:
            raise RuntimeError("call context is unavailable")
        while True:
            await self._address_changed.wait()
            self._address_changed.clear()
            try:
                await context.revoke_invalidated_address()
            except (httpx.HTTPError, TimeoutError, ValueError, SemanticInferenceError):
                if not context.hazard_latched:
                    raise
                logger.warning("Address revocation failed after a hazard was latched")
                return

    async def close(self) -> None:
        try:
            await self.observer.close()
        finally:
            self._question_pending = None
            self._question_armed = False
            self._question_tracker.clear()
            self._announcement_pending = None
            self._announcement_armed = False
            self._announcement_tracker.clear()
            self._clarification_pending = None
            self._clarification_armed = False
            self._clarification_after_ms = None
            self._clarification_tracker.clear()
            self._intake_prompt_pending = None
            self._intake_prompt_armed = None
            self._close_pending = None
            self._close_armed = False
            self._close_tracker.clear()
            self._handoff_pending = None
            self._handoff_armed = False
            self._handoff_tracker.clear()
            self._terminal_pending = None
            self._terminal_armed = None
            self._issue_handled_turns.clear()
            while not self._live_events.empty():
                self._live_events.get_nowait()
            if self._call_context is not None:
                await self._call_context.close()

    async def announce_transfer(self, expected: WorkflowSnapshot, *, timeout: float) -> None:
        if timeout <= 0:
            raise ValueError("announcement timeout must be positive")
        if self._announcement_active:
            raise ValueError("transfer announcement is already pending")
        self._announcement_active = True
        event_id = str(uuid4())
        self._question_pending = None
        self._question_armed = False
        self._question_tracker.clear()
        self._clarification_pending = None
        self._clarification_armed = False
        self._clarification_after_ms = None
        self._clarification_tracker.clear()
        self._intake_prompt_pending = None
        self._intake_prompt_armed = None
        self._close_pending = None
        self._close_armed = False
        self._close_tracker.clear()
        self._handoff_pending = None
        self._handoff_armed = False
        self._handoff_tracker.clear()
        self._terminal_pending = None
        self._terminal_armed = None
        self._terminal_observed.set()
        self._announcement_observed.clear()
        self.announcement_end_ms = None
        self._announcement_tracker.clear()
        self._announcement_pending = (event_id, expected)
        try:
            sent = await self._directives.append(
                Directive.ANNOUNCE_TRANSFER, expected, event_id=event_id
            )
            if not sent:
                raise ValueError("transfer announcement is stale or unavailable")
            await asyncio.wait_for(self._announcement_observed.wait(), timeout=timeout)
        finally:
            self._announcement_pending = None
            self._announcement_armed = False
            self._announcement_tracker.clear()
            self._announcement_active = False

    async def announce_terminal(
        self, directive: Directive, expected: WorkflowSnapshot, *, timeout: float
    ) -> None:
        prompts = {
            Directive.NORMAL_GOODBYE: NORMAL_GOODBYE,
            Directive.CLOSE_OFF_TOPIC: OFF_TOPIC_GOODBYE,
            Directive.TRANSFER_FAILURE: TRANSFER_FAILURE,
        }
        if directive not in prompts or timeout <= 0 or self._terminal_active:
            raise ValueError("invalid or pending terminal announcement")
        self._terminal_active = True
        self._terminal_observed.clear()
        self.terminal_end_ms = None
        event_id = str(uuid4())
        tracker = TerminalPromptEvidence(prompts[directive])
        self._terminal_pending = (event_id, expected, tracker)
        try:
            sent = await self._directives.append(directive, expected, event_id=event_id)
            if not sent:
                raise ValueError("terminal announcement is stale or unavailable")
            await asyncio.wait_for(self._terminal_observed.wait(), timeout=timeout)
        finally:
            self._terminal_pending = None
            self._terminal_armed = None
            tracker.clear()
            self._terminal_active = False

    async def _observe_output(self) -> None:
        while True:
            event = await self._live_events.get()
            if event["type"] == "session.thinking.appended":
                announcement = self._announcement_pending
                if announcement is not None and event.get("client_event_id") == announcement[0]:
                    self._announcement_pending = None
                    snapshot = self.workflow.snapshot
                    if snapshot.call_id != announcement[1].call_id or not (
                        snapshot.disposition is ObservationDisposition.ESCALATE
                        or (
                            snapshot.phase is WorkflowPhase.TRANSFERRING
                            and snapshot.disposition is not ObservationDisposition.CLOSED
                        )
                    ):
                        continue
                    end_ms = event.get("end_ms")
                    if type(end_ms) is not int or end_ms < 0:
                        raise ValueError("invalid transfer directive acknowledgement")
                    self._announcement_tracker.arm(after_ms=end_ms)
                    self._announcement_armed = True
                    continue
                clarification = self._clarification_pending
                if clarification is not None and event.get("client_event_id") == clarification[0]:
                    self._clarification_pending = None
                    if self.workflow.snapshot != clarification[1]:
                        continue
                    end_ms = event.get("end_ms")
                    if type(end_ms) is not int or end_ms < 0:
                        raise ValueError("invalid issue clarification acknowledgement")
                    self._clarification_tracker.arm(after_ms=end_ms)
                    self._clarification_armed = True
                    continue
                intake_prompt = self._intake_prompt_pending
                if intake_prompt is not None and event.get("client_event_id") == intake_prompt[0]:
                    self._intake_prompt_pending = None
                    if self.workflow.snapshot != intake_prompt[1]:
                        continue
                    end_ms = event.get("end_ms")
                    if type(end_ms) is not int or end_ms < 0:
                        raise ValueError("invalid intake prompt acknowledgement")
                    intake_prompt[3].arm(after_ms=end_ms)
                    self._intake_prompt_armed = intake_prompt[1:]
                    continue
                closing = self._close_pending
                if closing is not None and event.get("client_event_id") == closing[0]:
                    self._close_pending = None
                    if self.workflow.snapshot != closing[1]:
                        continue
                    end_ms = event.get("end_ms")
                    if type(end_ms) is not int or end_ms < 0:
                        raise ValueError("invalid closing prompt acknowledgement")
                    self._close_tracker.arm(after_ms=end_ms)
                    self._close_armed = True
                    continue
                handoff = self._handoff_pending
                if handoff is not None and event.get("client_event_id") == handoff[0]:
                    self._handoff_pending = None
                    if self.workflow.snapshot != handoff[1]:
                        continue
                    end_ms = event.get("end_ms")
                    if type(end_ms) is not int or end_ms < 0:
                        raise ValueError("invalid handoff prompt acknowledgement")
                    self._handoff_tracker.arm(after_ms=end_ms)
                    self._handoff_armed = True
                    continue
                terminal = self._terminal_pending
                if terminal is not None and event.get("client_event_id") == terminal[0]:
                    self._terminal_pending = None
                    current = self.workflow.snapshot
                    expected = terminal[1]
                    if (
                        current.call_id != expected.call_id
                        or current.phase is not expected.phase
                        or current.disposition is not expected.disposition
                    ):
                        continue
                    end_ms = event.get("end_ms")
                    if type(end_ms) is not int or end_ms < 0:
                        raise ValueError("invalid terminal prompt acknowledgement")
                    terminal[2].arm(after_ms=end_ms)
                    self._terminal_armed = terminal[1:]
                    continue
                pending = self._question_pending
                if pending is None or event.get("client_event_id") != pending[0]:
                    continue
                self._question_pending = None
                snapshot = self.workflow.snapshot
                if snapshot != pending[1]:
                    continue
                end_ms = event.get("end_ms")
                if type(end_ms) is not int or end_ms < 0:
                    raise ValueError("invalid safety directive acknowledgement")
                self._question_tracker.arm(snapshot.revision.issue_revision, after_ms=end_ms)
                self._question_armed = True
            elif self._announcement_armed:
                end_ms = self._announcement_tracker.feed(event)
                if end_ms is not None:
                    self._announcement_armed = False
                    self.announcement_end_ms = end_ms
                    self._announcement_observed.set()
            elif self._clarification_armed:
                end_ms = self._clarification_tracker.feed(event)
                if end_ms is not None:
                    self._clarification_armed = False
                    self._clarification_after_ms = end_ms
            elif self._intake_prompt_armed is not None:
                snapshot, directive, tracker = self._intake_prompt_armed
                evidence = tracker.feed(event)
                if evidence is not None:
                    self._intake_prompt_armed = None
                    if self.workflow.snapshot != snapshot:
                        continue
                    try:
                        if directive is Directive.REVIEW_ISSUE:
                            await self.workflow.record_review_prompt(snapshot.revision, evidence)
                        else:
                            await self.workflow.record_text_offer(snapshot.revision, evidence)
                    except ValueError:
                        if self.workflow.snapshot == snapshot:
                            raise
            elif self._close_armed:
                end_ms = self._close_tracker.feed(event)
                if end_ms is not None:
                    self._close_armed = False
                    snapshot = self.workflow.snapshot
                    if (
                        snapshot.phase is not WorkflowPhase.CALL_CLOSE
                        or snapshot.disposition is not ObservationDisposition.CONTINUE
                        or snapshot.close_question_sequence is not None
                    ):
                        continue
                    try:
                        await self.workflow.record_close_prompt(snapshot.revision, end_ms)
                    except ValueError:
                        if self.workflow.snapshot == snapshot:
                            raise
            elif self._handoff_armed:
                end_ms = self._handoff_tracker.feed(event)
                if end_ms is not None:
                    self._handoff_armed = False
                    snapshot = self.workflow.snapshot
                    if (
                        snapshot.phase is not WorkflowPhase.HANDOFF
                        or snapshot.disposition is not ObservationDisposition.CONTINUE
                        or snapshot.handoff_question_sequence is not None
                    ):
                        continue
                    try:
                        await self.workflow.record_handoff_prompt(snapshot.revision, end_ms)
                    except ValueError:
                        if self.workflow.snapshot == snapshot:
                            raise
            elif self._terminal_armed is not None:
                expected, tracker = self._terminal_armed
                end_ms = tracker.feed(event)
                if end_ms is not None:
                    self._terminal_armed = None
                    current = self.workflow.snapshot
                    if (
                        current.call_id == expected.call_id
                        and current.phase is expected.phase
                        and current.disposition is expected.disposition
                    ):
                        self.terminal_end_ms = end_ms
                        self._terminal_observed.set()
            elif self._question_armed:
                evidence = self._question_tracker.feed(event)
                if evidence is not None:
                    self._question_armed = False
                    snapshot = self.workflow.snapshot
                    if (
                        snapshot.disposition is not ObservationDisposition.CONTINUE
                        or snapshot.phase is not WorkflowPhase.INTAKE
                        or snapshot.off_topic_streak
                        or snapshot.revision.issue_revision != evidence.issue_revision
                    ):
                        continue
                    try:
                        await self.workflow.record_safety_question(snapshot.revision, evidence)
                    except ValueError:
                        if self.workflow.snapshot == snapshot:
                            raise

    async def _watch_hazards(self) -> None:
        while True:
            snapshot = self.workflow.snapshot
            if snapshot.disposition is ObservationDisposition.ESCALATE:
                await self._on_hazard(snapshot)
                return
            if snapshot.disposition is ObservationDisposition.CLOSED:
                return
            await self.observer.state.wait_for_change(snapshot.change_number)

    async def _watch_safety_fallback(self, timeout: float) -> None:
        deadline: float | None = None
        loop = asyncio.get_running_loop()
        while True:
            snapshot = self.workflow.snapshot
            if snapshot.disposition in {
                ObservationDisposition.CLOSED,
                ObservationDisposition.ESCALATE,
                ObservationDisposition.CLOSE_OFF_TOPIC,
            } or snapshot.phase is WorkflowPhase.TRANSFERRING:
                return
            if (
                snapshot.phase is WorkflowPhase.INTAKE
                and snapshot.intake.description
                and not snapshot.intake.safety_cleared
            ):
                if deadline is None:
                    deadline = loop.time() + timeout
                remaining = deadline - loop.time()
                if remaining <= 0:
                    try:
                        await self.workflow.begin_safety_fallback(snapshot.revision)
                    except ValueError:
                        if self.workflow.snapshot == snapshot:
                            raise
                    else:
                        if self._on_requested_transfer is None:
                            raise RuntimeError("safety fallback transfer action is unavailable")
                        await self._on_requested_transfer(self.workflow.snapshot)
                        return
                    continue
                try:
                    await asyncio.wait_for(
                        self.observer.state.wait_for_change(snapshot.change_number), remaining
                    )
                except TimeoutError:
                    pass
            else:
                deadline = None
                await self.observer.state.wait_for_change(snapshot.change_number)

    async def _drive(self) -> None:
        last_sent: tuple[object, ...] | None = None
        last_status_change: int | None = None
        last_duplicate_change: int | None = None
        last_created_change: int | None = None
        closing_interrupted = False
        while True:
            snapshot = self.workflow.snapshot
            if snapshot.disposition in {
                ObservationDisposition.CLOSED,
                ObservationDisposition.ESCALATE,
            }:
                return
            if snapshot.phase is WorkflowPhase.TRANSFERRING:
                if snapshot.safety_fallback:
                    return
                if self._on_requested_transfer is None:
                    raise RuntimeError("requested transfer action is unavailable")
                await self._on_requested_transfer(snapshot)
                return
            if snapshot.disposition is ObservationDisposition.CLOSE_OFF_TOPIC:
                if await self._on_off_topic_close(snapshot) is not False:
                    return
                await self.observer.state.wait_for_change(snapshot.change_number)
                continue
            if snapshot.disposition is ObservationDisposition.OBSERVING:
                await self.observer.state.wait_for_change(snapshot.change_number)
                continue
            if snapshot.phase is WorkflowPhase.FINISHING:
                if closing_interrupted:
                    if snapshot.disposition is not ObservationDisposition.CONTINUE:
                        await self.observer.state.wait_for_change(snapshot.change_number)
                        continue
                    try:
                        await self.workflow.resume_interrupted_close(snapshot.revision)
                    except ValueError:
                        if self.workflow.snapshot == snapshot:
                            raise
                    else:
                        closing_interrupted = False
                        if self.workflow.snapshot.phase is WorkflowPhase.RESOLVE_INTENT:
                            self._reset_for_new_request()
                    continue
                if self._on_normal_close is None:
                    raise RuntimeError("normal call-close action is unavailable")
                if await self._on_normal_close(snapshot) is not False:
                    return
                closing_interrupted = True
                await self.observer.state.wait_for_change(snapshot.change_number)
                continue
            if snapshot.disposition is ObservationDisposition.CLARIFY:
                directive = Directive.CLARIFY
            elif snapshot.off_topic_streak:
                directive = Directive.REDIRECT
            elif snapshot.pending is not None:
                await self.observer.state.wait_for_change(snapshot.change_number)
                continue
            elif snapshot.phase is WorkflowPhase.RESOLVE_INTENT:
                if self._unmatched_handoff:
                    try:
                        await self.workflow.request_handoff(snapshot.revision)
                    except ValueError:
                        if self.workflow.snapshot == snapshot:
                            raise
                    continue
                candidates = [
                    turn
                    for turn in self.observer.state.turns[snapshot.request_start :]
                    if not turn.uncertain and turn.observation.intent is not None
                ]
                intents = {turn.observation.intent for turn in candidates}
                if len(intents) == 1:
                    try:
                        await self.workflow.select_intent(snapshot.revision, candidates[0].turn_id)
                    except ValueError:
                        if self.workflow.snapshot == snapshot:
                            raise
                    continue
                directive = Directive.RESOLVE_INTENT
            elif snapshot.phase is WorkflowPhase.STATUS:
                if self._automatic_status and snapshot.address.ready:
                    if last_status_change == snapshot.change_number:
                        await self.observer.state.wait_for_change(snapshot.change_number)
                        continue
                    try:
                        sent, completed = await self._present_status(snapshot)
                    except StaleWorkflowResult:
                        continue
                    except AddressVerificationFailed:
                        if self._on_requested_transfer is not None:
                            try:
                                await self.workflow.request_handoff(snapshot.revision)
                            except ValueError:
                                if self.workflow.snapshot == snapshot:
                                    raise
                            continue
                        directive = Directive.ADDRESS_UNVERIFIED
                    except (httpx.HTTPError, TimeoutError, ValueError):
                        if self.workflow.snapshot != snapshot:
                            continue
                        logger.warning("Verified status lookup is unavailable")
                        directive = Directive.STATUS_UNAVAILABLE
                    else:
                        if not sent and self.workflow.snapshot == snapshot:
                            raise RuntimeError(
                                "current status directive was unexpectedly suppressed"
                            )
                        if sent:
                            last_status_change = snapshot.change_number
                            if completed and self._on_normal_close is not None:
                                try:
                                    await self.workflow.begin_close(snapshot.revision)
                                except ValueError:
                                    if self.workflow.snapshot == snapshot:
                                        raise
                                continue
                        await self.observer.state.wait_for_change(snapshot.change_number)
                        continue
                else:
                    directive = Directive.STATUS
            elif snapshot.phase is WorkflowPhase.CALL_CLOSE:
                if snapshot.close_question_sequence is None:
                    directive = Directive.CLOSE_QUESTION
                else:
                    answer = next(
                        (
                            turn
                            for turn in reversed(
                                self.observer.state.turns[snapshot.request_start :]
                            )
                            if not turn.uncertain
                            and turn.start_ms is not None
                            and turn.start_ms > snapshot.close_question_sequence
                            and (
                                turn.observation.close_decision in {"finish", "continue"}
                                or turn.observation.intent is not None
                            )
                        ),
                        None,
                    )
                    if answer is None:
                        await self.observer.state.wait_for_change(snapshot.change_number)
                        continue
                    try:
                        await self.workflow.accept_close_answer(snapshot.revision, answer.turn_id)
                    except ValueError:
                        if self.workflow.snapshot == snapshot:
                            raise
                    else:
                        if self.workflow.snapshot.phase is WorkflowPhase.RESOLVE_INTENT:
                            self._reset_for_new_request()
                    continue
            elif snapshot.phase is WorkflowPhase.HANDOFF:
                if snapshot.handoff_question_sequence is None:
                    directive = Directive.HANDOFF_QUESTION
                else:
                    answer = next(
                        (
                            turn
                            for turn in reversed(self.observer.state.turns)
                            if not turn.uncertain
                            and turn.start_ms is not None
                            and turn.start_ms > snapshot.handoff_question_sequence
                            and turn.observation.close_decision in {"continue", "finish"}
                        ),
                        None,
                    )
                    if answer is None:
                        await self.observer.state.wait_for_change(snapshot.change_number)
                        continue
                    try:
                        await self.workflow.accept_handoff_answer(snapshot.revision, answer.turn_id)
                    except ValueError:
                        if self.workflow.snapshot == snapshot:
                            raise
                    continue
            else:
                issue_turns = [
                    turn
                    for turn in self.observer.state.turns[snapshot.request_start :]
                    if not turn.uncertain
                    and turn.turn_id not in self._issue_handled_turns
                    and turn.observation.intent != "status"
                    and turn.observation.issue_description is not None
                ]
                descriptions = {turn.observation.issue_description for turn in issue_turns}
                if self._issue_conflicted:
                    clarification_turns = [
                        turn
                        for turn in issue_turns
                        if self._clarification_after_ms is not None
                        and turn.start_ms is not None
                        and turn.start_ms > self._clarification_after_ms
                        and turn.revision.issue_revision == snapshot.revision.issue_revision
                    ]
                    clarified_descriptions = {
                        turn.observation.issue_description for turn in clarification_turns
                    }
                    if len(clarified_descriptions) == 1:
                        description = next(iter(clarified_descriptions))
                        if description is None:
                            raise ValueError("clarification has no issue description")
                        try:
                            await self.workflow.set_issue_description(
                                snapshot.revision, description
                            )
                        except ValueError:
                            if self.workflow.snapshot == snapshot:
                                raise
                        else:
                            self._issue_handled_turns.update(turn.turn_id for turn in issue_turns)
                            self._issue_conflicted = False
                            self._clarification_after_ms = None
                        continue
                    directive = Directive.CLARIFY_ISSUE
                elif not snapshot.intake.description and len(descriptions) == 1:
                    description = next(iter(descriptions))
                    if not description or not description.strip() or len(description) > 512:
                        raise ValueError("invalid observed issue description")
                    try:
                        await self.workflow.set_issue_description(snapshot.revision, description)
                    except ValueError:
                        if self.workflow.snapshot == snapshot:
                            raise
                    else:
                        self._issue_handled_turns.update(turn.turn_id for turn in issue_turns)
                    continue
                else:
                    conflict = (not snapshot.intake.description and len(descriptions) > 1) or (
                        bool(snapshot.intake.description)
                        and any(
                            description != snapshot.intake.description
                            for description in descriptions
                        )
                    )
                    if conflict and snapshot.intake.description:
                        try:
                            await self.workflow.set_issue_description(
                                snapshot.revision, snapshot.intake.description
                            )
                        except ValueError:
                            if self.workflow.snapshot == snapshot:
                                raise
                        else:
                            self._issue_conflicted = True
                            self._issue_handled_turns.update(turn.turn_id for turn in issue_turns)
                        continue
                    if conflict:
                        self._issue_conflicted = True
                        self._issue_handled_turns.update(turn.turn_id for turn in issue_turns)
                        directive = Directive.CLARIFY_ISSUE
                    else:
                        self._issue_handled_turns.update(turn.turn_id for turn in issue_turns)
                        directive = None
                if not self._issue_conflicted and directive is None:
                    if (
                        snapshot.intake.safety_question_sequence is not None
                        and not snapshot.intake.safety_cleared
                    ):
                        answer = next(
                            (
                                turn
                                for turn in reversed(self.observer.state.turns)
                                if not turn.uncertain
                                and turn.revision.issue_revision == snapshot.revision.issue_revision
                                and turn.observation.safety == "no_danger"
                                and turn.start_ms is not None
                                and turn.start_ms > snapshot.intake.safety_question_sequence
                            ),
                            None,
                        )
                        if answer is not None:
                            try:
                                await self.workflow.record_safety_answer(
                                    snapshot.revision, answer.turn_id
                                )
                            except ValueError:
                                if self.workflow.snapshot == snapshot:
                                    raise
                            continue
                    if snapshot.intake.review_sequence is not None:
                        after = (
                            snapshot.intake.approval_sequence
                            if snapshot.intake.approval_sequence is not None
                            else snapshot.intake.review_sequence
                        )
                        changed = next(
                            (
                                turn
                                for turn in reversed(self.observer.state.turns)
                                if not turn.uncertain
                                and turn.revision.issue_revision == snapshot.revision.issue_revision
                                and turn.observation.review_decision == "change"
                                and turn.start_ms is not None
                                and turn.start_ms > after
                            ),
                            None,
                        )
                        if changed is not None:
                            try:
                                await self.workflow.set_issue_description(
                                    snapshot.revision, snapshot.intake.description
                                )
                            except ValueError:
                                if self.workflow.snapshot == snapshot:
                                    raise
                            else:
                                self._issue_conflicted = True
                            continue
                    if (
                        self._intake_coordinator is not None
                        and snapshot.intake.duplicate is DuplicateResult.CLEAR
                        and not self._intake_coordinator.is_bound(snapshot)
                    ):
                        try:
                            await self.workflow.record_duplicate(
                                snapshot.revision, DuplicateResult.UNKNOWN
                            )
                        except ValueError:
                            if self.workflow.snapshot == snapshot:
                                raise
                        continue
                    if (
                        snapshot.intake.text_decision_sequence is not None
                        and snapshot.intake.text_offer_sequence is not None
                    ):
                        revised_choice = next(
                            (
                                turn
                                for turn in reversed(self.observer.state.turns)
                                if not turn.uncertain
                                and turn.revision.issue_revision == snapshot.revision.issue_revision
                                and turn.observation.sms_decision in {"accept", "decline"}
                                and turn.start_ms is not None
                                and turn.start_ms > snapshot.intake.text_decision_sequence
                            ),
                            None,
                        )
                        if revised_choice is not None:
                            try:
                                await self.workflow.record_text_choice(
                                    snapshot.revision, revised_choice.turn_id
                                )
                            except ValueError:
                                if self.workflow.snapshot == snapshot:
                                    raise
                            continue
                    if snapshot.intake.description and not snapshot.intake.safety_cleared:
                        directive = Directive.SAFETY_QUESTION
                    elif snapshot.intake.duplicate is DuplicateResult.DUPLICATE:
                        directive = Directive.DUPLICATE
                    elif (
                        self._intake_coordinator is not None
                        and snapshot.intake.safety_cleared
                        and snapshot.intake.duplicate is DuplicateResult.UNKNOWN
                        and snapshot.address.ready
                    ):
                        if last_duplicate_change == snapshot.change_number:
                            directive = Directive.DUPLICATE_UNCERTAIN
                        else:
                            try:
                                await self._intake_coordinator.check_duplicates(snapshot)
                            except StaleIntakeResult:
                                continue
                            except IntakeAddressNotVerified:
                                if self._on_requested_transfer is not None:
                                    try:
                                        await self.workflow.request_handoff(snapshot.revision)
                                    except ValueError:
                                        if self.workflow.snapshot == snapshot:
                                            raise
                                    continue
                                directive = Directive.ADDRESS_UNVERIFIED
                            except (
                                httpx.HTTPError,
                                TimeoutError,
                                ValueError,
                                SemanticInferenceError,
                            ):
                                if self.workflow.snapshot != snapshot:
                                    continue
                                logger.warning("Verified intake duplicate check is unavailable")
                                directive = Directive.INTAKE_UNAVAILABLE
                            else:
                                last_duplicate_change = self.workflow.snapshot.change_number
                                continue
                    elif snapshot.intake.duplicate is DuplicateResult.CLEAR:
                        if snapshot.intake.review_sequence is None:
                            directive = Directive.REVIEW_ISSUE
                        elif not snapshot.intake.approved:
                            review_turn = next(
                                (
                                    turn
                                    for turn in reversed(self.observer.state.turns)
                                    if not turn.uncertain
                                    and turn.revision.issue_revision
                                    == snapshot.revision.issue_revision
                                    and turn.observation.review_decision in {"approve", "change"}
                                    and turn.start_ms is not None
                                    and turn.start_ms > snapshot.intake.review_sequence
                                ),
                                None,
                            )
                            if review_turn is not None:
                                try:
                                    if review_turn.observation.review_decision == "approve":
                                        await self.workflow.record_review_approval(
                                            snapshot.revision, review_turn.turn_id
                                        )
                                    else:
                                        await self.workflow.set_issue_description(
                                            snapshot.revision, snapshot.intake.description
                                        )
                                except ValueError:
                                    if self.workflow.snapshot == snapshot:
                                        raise
                                else:
                                    if review_turn.observation.review_decision == "change":
                                        self._issue_conflicted = True
                                continue
                            await self.observer.state.wait_for_change(snapshot.change_number)
                            continue
                        elif snapshot.intake.text_offer_sequence is None:
                            if self._intake_coordinator is not None:
                                try:
                                    await self._intake_coordinator.record_review(snapshot)
                                except StaleIntakeResult:
                                    continue
                                except (httpx.HTTPError, TimeoutError, ValueError):
                                    if self.workflow.snapshot != snapshot:
                                        continue
                                    logger.warning("Verified intake review is unavailable")
                                    directive = Directive.INTAKE_UNAVAILABLE
                                else:
                                    directive = Directive.TEXT_OFFER
                            else:
                                directive = Directive.TEXT_OFFER
                        elif snapshot.intake.text_updates is None:
                            choice = next(
                                (
                                    turn
                                    for turn in reversed(self.observer.state.turns)
                                    if not turn.uncertain
                                    and turn.revision.issue_revision
                                    == snapshot.revision.issue_revision
                                    and turn.observation.sms_decision in {"accept", "decline"}
                                    and turn.start_ms is not None
                                    and turn.start_ms > snapshot.intake.text_offer_sequence
                                ),
                                None,
                            )
                            if choice is not None:
                                try:
                                    await self.workflow.record_text_choice(
                                        snapshot.revision, choice.turn_id
                                    )
                                except ValueError:
                                    if self.workflow.snapshot == snapshot:
                                        raise
                                continue
                            await self.observer.state.wait_for_change(snapshot.change_number)
                            continue
                        else:
                            if self._intake_coordinator is None or self._call_context is None:
                                await self.observer.state.wait_for_change(snapshot.change_number)
                                continue
                            if last_created_change == snapshot.change_number:
                                await self.observer.state.wait_for_change(snapshot.change_number)
                                continue
                            try:
                                await self._intake_coordinator.record_text_choice(snapshot)
                                order = await self._intake_coordinator.create(snapshot)
                                sent = await self._directives.order_created(
                                    snapshot,
                                    order,
                                    allowed=lambda: (
                                        self._call_context is not None
                                        and self._call_context.status_available
                                    ),
                                )
                            except StaleIntakeResult:
                                continue
                            except (httpx.HTTPError, TimeoutError, ValueError):
                                if self.workflow.snapshot != snapshot:
                                    continue
                                logger.warning("Verified order creation is unavailable")
                                directive = Directive.INTAKE_UNAVAILABLE
                            else:
                                if not sent and self.workflow.snapshot == snapshot:
                                    raise RuntimeError(
                                        "current order confirmation was unexpectedly suppressed"
                                    )
                                if sent:
                                    last_created_change = snapshot.change_number
                                    if self._on_normal_close is not None:
                                        try:
                                            await self.workflow.begin_close(snapshot.revision)
                                        except ValueError:
                                            if self.workflow.snapshot == snapshot:
                                                raise
                                        continue
                                await self.observer.state.wait_for_change(snapshot.change_number)
                                continue
                    else:
                        directive = Directive.INTAKE
            if directive is None:
                raise RuntimeError("workflow has no directive")
            key = (
                snapshot.phase,
                snapshot.revision.issue_revision,
                directive,
                len(self.observer.state.turns),
                self.observer.state.pending_clarifications,
                snapshot.off_topic_streak,
            )
            if key == last_sent:
                await self.observer.state.wait_for_change(snapshot.change_number)
                continue
            event_id = str(uuid4())
            if directive is Directive.SAFETY_QUESTION:
                self._question_tracker.clear()
                self._question_armed = False
                self._question_pending = (event_id, snapshot)
            else:
                self._question_tracker.clear()
                self._question_armed = False
                self._question_pending = None
            if directive is Directive.CLARIFY_ISSUE:
                self._clarification_tracker.clear()
                self._clarification_armed = False
                self._clarification_after_ms = None
                self._clarification_pending = (event_id, snapshot)
            else:
                self._clarification_tracker.clear()
                self._clarification_armed = False
                self._clarification_pending = None
            if directive is Directive.CLOSE_QUESTION:
                self._close_tracker.clear()
                self._close_armed = False
                self._close_pending = (event_id, snapshot)
            else:
                self._close_tracker.clear()
                self._close_armed = False
                self._close_pending = None
            if directive is Directive.HANDOFF_QUESTION:
                self._handoff_tracker.clear()
                self._handoff_armed = False
                self._handoff_pending = (event_id, snapshot)
            else:
                self._handoff_tracker.clear()
                self._handoff_armed = False
                self._handoff_pending = None
            if directive in {Directive.REVIEW_ISSUE, Directive.TEXT_OFFER}:
                prompt = (
                    issue_review_prompt(snapshot.intake.description)
                    if directive is Directive.REVIEW_ISSUE
                    else TEXT_UPDATES_QUESTION
                )
                tracker = IntakePromptEvidence(
                    snapshot.call_id, snapshot.revision.issue_revision, prompt
                )
                self._intake_prompt_armed = None
                self._intake_prompt_pending = (event_id, snapshot, directive, tracker)
                sent = await self._directives.intake_prompt(directive, snapshot, event_id=event_id)
            else:
                self._intake_prompt_pending = None
                self._intake_prompt_armed = None
                sent = await self._directives.append(directive, snapshot, event_id=event_id)
            if not sent and self._question_pending == (event_id, snapshot):
                self._question_pending = None
            if not sent and self._clarification_pending == (event_id, snapshot):
                self._clarification_pending = None
            if not sent and self._close_pending == (event_id, snapshot):
                self._close_pending = None
            if not sent and self._handoff_pending == (event_id, snapshot):
                self._handoff_pending = None
            if not sent and self._intake_prompt_pending is not None:
                if self._intake_prompt_pending[0] == event_id:
                    self._intake_prompt_pending = None
            if not sent and self.workflow.snapshot == snapshot:
                raise RuntimeError("current Live directive was unexpectedly suppressed")
            if sent:
                last_sent = key
            await self.observer.state.wait_for_change(snapshot.change_number)
