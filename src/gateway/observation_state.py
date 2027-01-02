from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .call_context import CustomerAddress, OpenOrder
from .call_observer import (
    CallerObservation,
    ExpectedAnswer,
    ObservationContext,
    ObservationInput,
    ObservationResult,
)
from .native_checkpoint import NativeCheckpointObserver, ObservationInterpreter
from .observation_fence import ObservationFence, ObservationRevision
from .transcript import TranscriptCandidate

logger = logging.getLogger(__name__)


class ObservationDisposition(StrEnum):
    CLOSED = "closed"
    CONTINUE = "continue"
    CLARIFY = "clarify"
    CLOSE_OFF_TOPIC = "close_off_topic"
    ESCALATE = "escalate"


@dataclass(frozen=True, slots=True)
class ObservedTurn:
    turn_id: str
    event_ids: tuple[str, ...]
    uncertain: bool
    boundary_inferred: bool
    observation: CallerObservation = field(repr=False)
    revision: ObservationRevision
    expected_answer: ExpectedAnswer | None
    start_ms: int | None = None
    end_ms: int | None = None
    close_basis: str | None = None
    question_event_ids: tuple[str, ...] = ()
    question_end_ms: int | None = None
    workflow_phase: str | None = None


class ObservationState:
    """Call-local observation ledger; observations never authorize backend actions."""

    def __init__(self, call_id: str, generation: int, *, max_turns: int = 256) -> None:
        if not 1 <= max_turns <= 8192:
            raise ValueError("invalid observation state limit")
        self._call_id = call_id
        self._max_turns = max_turns
        self._turns: list[ObservedTurn] = []
        self._settled: set[str] = set()
        self._unavailable: set[str] = set()
        self._stale: set[str] = set()
        self._resolved: set[str] = set()
        self._native_failures: dict[str, frozenset[str]] = {}
        self._off_topic_streak = 0
        self._off_topic_close = False
        self._escalated = False
        self._closed = False
        self._hazard_handler: Callable[[], None] | None = None
        self._close_handler: Callable[[], None] | None = None
        self._address_handler: Callable[[], None] | None = None
        self._change_number = 0
        self._changed = asyncio.Event()
        self._fence = ObservationFence(
            call_id,
            ObservationRevision(generation, 0, 0),
            on_observation=self._observe,
            on_hazard=self._hazard,
            on_unavailable=self._failed,
            on_stale=self._outdated,
        )

    def revision(self) -> ObservationRevision:
        return self._fence.revision()

    def belongs_to(self, call_id: str) -> bool:
        return self._call_id == call_id

    def set_workflow_handlers(
        self, on_hazard: Callable[[], None], on_close: Callable[[], None]
    ) -> None:
        if self._closed or self._hazard_handler is not None:
            raise ValueError("workflow handlers are unavailable or already set")
        self._hazard_handler = on_hazard
        self._close_handler = on_close
        if self._escalated:
            on_hazard()

    def set_address_handler(self, on_change: Callable[[], None]) -> None:
        if self._closed or self._address_handler is not None:
            raise ValueError("address handler is unavailable or already set")
        self._address_handler = on_change

    @property
    def change_number(self) -> int:
        return self._change_number

    def _notify(self) -> None:
        self._change_number += 1
        self._changed.set()

    def native_delegation_received(self) -> None:
        self._notify()

    async def wait_for_change(self, after: int) -> int:
        if type(after) is not int or after < 0 or after > self._change_number:
            raise ValueError("invalid observation change number")
        while after == self._change_number:
            if self._closed:
                raise RuntimeError("call observation state is closed")
            self._changed.clear()
            await self._changed.wait()
        return self._change_number

    @property
    def disposition(self) -> ObservationDisposition:
        if self._closed:
            return ObservationDisposition.CLOSED
        if self._escalated:
            return ObservationDisposition.ESCALATE
        if self._off_topic_close:
            return ObservationDisposition.CLOSE_OFF_TOPIC
        if self._unavailable or self._stale:
            return ObservationDisposition.CLARIFY
        return ObservationDisposition.CONTINUE

    @property
    def turns(self) -> tuple[ObservedTurn, ...]:
        return tuple(
            ObservedTurn(
                turn.turn_id,
                turn.event_ids,
                turn.uncertain,
                turn.boundary_inferred,
                turn.observation.model_copy(deep=True),
                turn.revision,
                turn.expected_answer,
                turn.start_ms,
                turn.end_ms,
                turn.close_basis,
                turn.question_event_ids,
                turn.question_end_ms,
                turn.workflow_phase,
            )
            for turn in self._turns
        )

    @property
    def off_topic_streak(self) -> int:
        return self._off_topic_streak

    @property
    def pending_clarifications(self) -> frozenset[str]:
        return frozenset(self._unavailable | self._stale)

    async def transition(
        self,
        expected: ObservationRevision,
        workflow_revision: int,
        issue_revision: int,
        apply: Callable[[], None],
    ) -> None:
        """Apply a synchronous local mutation under the observation and hazard fence."""

        def guarded() -> None:
            if self._escalated or self._off_topic_close or self._closed:
                raise ValueError("routine workflow transition is no longer available")
            apply()
            self._notify()

        await self._fence.transition(expected, workflow_revision, issue_revision, guarded)

    async def observed(self, candidate: TranscriptCandidate, result: ObservationResult) -> None:
        self._check_provenance(candidate, result.source)
        await self._fence.observed(candidate, result)

    @staticmethod
    def _check_provenance(candidate: TranscriptCandidate, source: ObservationInput) -> None:
        if (
            candidate.turn_id != source.turn_id
            or candidate.event_ids != source.transcript_event_ids
            or candidate.text != source.utterance
        ):
            raise ValueError("candidate and source provenance do not match")

    async def unavailable(self, candidate: TranscriptCandidate, source: ObservationInput) -> None:
        self._check_provenance(candidate, source)
        await self._fence.unavailable(candidate, source)

    def _reserve(self, turn_id: str) -> None:
        known = self._settled | self._unavailable | self._stale | self._resolved
        if turn_id not in known and len(known) >= self._max_turns:
            raise RuntimeError("observation state turn limit exceeded")

    def _observe(
        self, candidate: TranscriptCandidate, result: ObservationResult
    ) -> ObservationRevision | None:
        if (
            self._escalated
            or self._off_topic_close
            or not candidate.final
            or candidate.turn_id in self._settled | self._resolved
        ):
            logger.debug(
                "Observation ignored: call=%s turn=%s final=%s "
                "reason=terminal_or_settled_or_partial",
                self._call_id, candidate.turn_id, candidate.final,
            )
            return None
        self._reserve(candidate.turn_id)
        observation = result.observation
        if observation is None:
            raise ValueError("observation is missing")
        turn = ObservedTurn(
            candidate.turn_id,
            candidate.event_ids,
            candidate.uncertain,
            candidate.boundary_inferred,
            observation.model_copy(deep=True),
            ObservationRevision(
                result.source.generation,
                result.source.workflow_revision,
                result.source.issue_revision,
            ),
            result.source.expected_answer,
            candidate.start_ms,
            candidate.end_ms,
            result.close_basis,
            result.question_event_ids,
            result.question_end_ms,
            result.source.workflow_context.phase if result.source.workflow_context else None,
        )
        if self._address_handler is not None and (
            observation.street_number or observation.street_name or observation.city
        ):
            from .address_facts import collect_address

            if collect_address((*self._turns, turn)) != collect_address(tuple(self._turns)):
                self._address_handler()
        self._turns.append(turn)
        if not turn.uncertain:
            # A retry resolves only failures whose caller evidence it reinterprets.
            evidence = frozenset(result.source.transcript_event_ids)
            for identifier, failed_evidence in tuple(self._native_failures.items()):
                if failed_evidence <= evidence:
                    self._unavailable.discard(identifier)
                    self._stale.discard(identifier)
                    self._resolved.add(identifier)
                    del self._native_failures[identifier]
        self._settled.add(candidate.turn_id)
        self._unavailable.discard(candidate.turn_id)
        self._stale.discard(candidate.turn_id)
        # The call observer counts the streak from the conversation; validation requires it.
        self._off_topic_streak = observation.consecutive_off_topic_turns or 0
        self._off_topic_close = self._off_topic_streak >= 3
        logger.debug(
            "Observation accepted: call=%s turn=%s topic=%s off_topic_streak=%d uncertain=%s",
            self._call_id, candidate.turn_id, observation.topic,
            self._off_topic_streak, turn.uncertain,
        )
        self._notify()
        return None

    def _hazard(
        self, candidate: TranscriptCandidate, result: ObservationResult
    ) -> ObservationRevision | None:
        if self._escalated:
            return None
        self._escalated = True
        logger.debug(
            "Observation escalated: call=%s turn=%s", self._call_id, candidate.turn_id,
        )
        if self._hazard_handler is not None:
            self._hazard_handler()
        self._notify()
        revision = self.revision()
        return ObservationRevision(
            revision.generation, revision.workflow_revision + 1, revision.issue_revision
        )

    def _failed(self, candidate: TranscriptCandidate, source: ObservationInput) -> None:
        if self._escalated or candidate.turn_id in self._resolved | self._settled:
            logger.debug(
                "Observation failure ignored: call=%s turn=%s reason=terminal_or_settled",
                self._call_id, candidate.turn_id,
            )
            return
        self._reserve(candidate.turn_id)
        self._native_failures[candidate.turn_id] = frozenset(source.transcript_event_ids)
        changed = candidate.turn_id not in self._unavailable or self._off_topic_streak != 0
        self._off_topic_streak = 0
        self._unavailable.add(candidate.turn_id)
        logger.debug(
            "Observation unavailable: call=%s turn=%s", self._call_id, candidate.turn_id,
        )
        if changed:
            if self._address_handler is not None:
                self._address_handler()
            self._notify()

    def _outdated(self, candidate: TranscriptCandidate, source: ObservationInput) -> None:
        if self._escalated or candidate.turn_id in self._resolved | self._settled:
            logger.debug(
                "Observation stale ignored: call=%s turn=%s reason=terminal_or_settled",
                self._call_id, candidate.turn_id,
            )
            return
        self._reserve(candidate.turn_id)
        self._native_failures[candidate.turn_id] = frozenset(source.transcript_event_ids)
        changed = candidate.turn_id not in self._stale or self._off_topic_streak != 0
        self._off_topic_streak = 0
        self._stale.add(candidate.turn_id)
        logger.debug(
            "Observation stale: call=%s turn=%s workflow_revision=%d "
            "issue_revision=%d current_workflow_revision=%d current_issue_revision=%d",
            self._call_id, candidate.turn_id, source.workflow_revision,
            source.issue_revision, self.revision().workflow_revision,
            self.revision().issue_revision,
        )
        if changed:
            if self._address_handler is not None:
                self._address_handler()
            self._notify()

    async def close(self) -> None:
        if self._closed:
            return
        await self._fence.close()
        self._closed = True
        self._turns.clear()
        self._settled.clear()
        self._unavailable.clear()
        self._stale.clear()
        self._resolved.clear()
        self._native_failures.clear()
        self._hazard_handler = None
        self._address_handler = None
        handler, self._close_handler = self._close_handler, None
        try:
            if handler is not None:
                handler()
        finally:
            self._notify()


class CallObservation:
    """Own the checkpoint observer and its call-local, non-authorizing state."""

    def __init__(
        self,
        call_id: str,
        generation: int,
        interpreter: ObservationInterpreter,
        *,
        expected_answer: Callable[[], ExpectedAnswer | None] | None = None,
        context: Callable[[], ObservationContext] | None = None,
    ) -> None:
        self.state = ObservationState(call_id, generation)
        self._closed = False
        self._observer = NativeCheckpointObserver(
            call_id, interpreter, self.state, self.state.revision,
            expected_answer=expected_answer, context=context,
        )

    def feed(self, event: dict[str, Any]) -> None:
        if self._closed:
            raise RuntimeError("call observation is closed")
        self._observer.feed(event)

    def feed_output(self, event: dict[str, Any]) -> None:
        self._observer.feed_output(event)

    def prepare_checkpoint(self, identifier: str) -> str | None:
        checkpoint_id = self._observer.prepare_checkpoint(identifier)
        self.state.native_delegation_received()
        return checkpoint_id

    async def native_checkpoint(
        self, identifier: str, *, reference_address: CustomerAddress | None,
        reference_orders: tuple[OpenOrder, ...] | None, issue_description: str | None,
    ) -> bool:
        return await self._observer.checkpoint(
            identifier, reference_address=reference_address, reference_orders=reference_orders,
            issue_description=issue_description,
        )

    @property
    def last_checkpoint_result(self) -> ObservationResult | None:
        return self._observer.last_result

    @property
    def routine_pending(self) -> bool:
        return self._observer.routine_pending

    @property
    def last_input_at(self) -> float | None:
        return self._observer.last_input_at

    @property
    def input_version(self) -> int:
        return self._observer.input_version

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._observer.close()
        finally:
            await self.state.close()
