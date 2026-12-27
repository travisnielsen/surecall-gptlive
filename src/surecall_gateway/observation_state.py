from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from .observation_dispatch import ObservationInterpreter
from .observation_fence import ObservationFence
from .semantic import ExpectedAnswer, ObservationInput, ObservationResult, SemanticObservation
from .transcript import TranscriptCandidate
from .transcript_observer import LiveTranscriptObserver, ObservationRevision


class ObservationDisposition(StrEnum):
    CLOSED = "closed"
    CONTINUE = "continue"
    OBSERVING = "observing"
    CLARIFY = "clarify"
    CLOSE_OFF_TOPIC = "close_off_topic"
    ESCALATE = "escalate"


@dataclass(frozen=True, slots=True)
class ObservedTurn:
    turn_id: str
    event_ids: tuple[str, ...]
    uncertain: bool
    boundary_inferred: bool
    observation: SemanticObservation = field(repr=False)
    revision: ObservationRevision
    expected_answer: ExpectedAnswer | None
    start_ms: int | None = None
    end_ms: int | None = None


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
        self._pending_input: set[str] = set()
        self._overlapped: set[str] = set()
        self._off_topic_streak = 0
        self._off_topic_close = False
        self._escalated = False
        self._closed = False
        self._hazard_handler: Callable[[], None] | None = None
        self._close_handler: Callable[[], None] | None = None
        self._address_handler: Callable[[], None] | None = None
        self._overlap_handler: Callable[[str], None] | None = None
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

    def set_overlap_handler(self, on_overlap: Callable[[str], None]) -> None:
        if self._closed or self._overlap_handler is not None:
            raise ValueError("overlap handler is unavailable or already set")
        self._overlap_handler = on_overlap

    @property
    def change_number(self) -> int:
        return self._change_number

    def _notify(self) -> None:
        self._change_number += 1
        self._changed.set()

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
        if self._pending_input:
            return ObservationDisposition.OBSERVING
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
            )
            for turn in self._turns
        )

    @property
    def off_topic_streak(self) -> int:
        return self._off_topic_streak

    @property
    def pending_clarifications(self) -> frozenset[str]:
        return frozenset(self._unavailable | self._stale)

    def input_pending(self, candidate: TranscriptCandidate) -> None:
        if self._closed:
            raise RuntimeError("call observation state is closed")
        if self._escalated:
            return
        self._pending_input.add(candidate.turn_id)
        overlaps = set(candidate.overlaps_turn_ids) - self._overlapped
        if overlaps:
            self._overlapped.update(overlaps)
            self._turns = [
                replace(turn, uncertain=True)
                if turn.turn_id in overlaps
                else turn
                for turn in self._turns
            ]
            self._off_topic_streak = 0
            self._off_topic_close = False
            if self._overlap_handler is not None:
                for turn_id in overlaps:
                    self._overlap_handler(turn_id)
        self._notify()

    def _settle_input(self, candidate: TranscriptCandidate) -> None:
        if candidate.final and candidate.turn_id in self._pending_input:
            self._pending_input.remove(candidate.turn_id)
            self._notify()

    async def advance(
        self, expected: ObservationRevision, workflow_revision: int, issue_revision: int
    ) -> None:
        await self.transition(expected, workflow_revision, issue_revision, lambda: None)

    async def transition(
        self,
        expected: ObservationRevision,
        workflow_revision: int,
        issue_revision: int,
        apply: Callable[[], None],
    ) -> None:
        """Apply a synchronous local mutation under the observation and hazard fence."""

        def guarded() -> None:
            if self._escalated or self._off_topic_close or self._closed or self._pending_input:
                raise ValueError("routine workflow transition is no longer available")
            apply()
            self._notify()

        await self._fence.transition(expected, workflow_revision, issue_revision, guarded)

    async def safety_fallback(
        self, expected: ObservationRevision, apply: Callable[[], None]
    ) -> None:
        def guarded() -> None:
            if self._escalated or self._off_topic_close or self._closed:
                raise ValueError("safety fallback is no longer available")
            apply()
            self._notify()

        await self._fence.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, guarded
        )

    async def resolve_clarification(self, expected: ObservationRevision, turn_id: str) -> None:
        """A trusted workflow calls this only after resolving the missing facts."""

        def resolve() -> None:
            if (
                self._escalated
                or self._pending_input
                or turn_id not in self._unavailable | self._stale
            ):
                raise ValueError("clarification is no longer pending")
            self._unavailable.discard(turn_id)
            self._stale.discard(turn_id)
            self._resolved.add(turn_id)
            self._notify()

        await self._fence.transition(
            expected, expected.workflow_revision + 1, expected.issue_revision, resolve
        )

    async def observed(self, candidate: TranscriptCandidate, result: ObservationResult) -> None:
        self._check_provenance(candidate, result.source)
        await self._fence.observed(candidate, result)
        if result.source.call_id == self._call_id and (
            result.source.generation == self.revision().generation
        ):
            self._settle_input(candidate)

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
        if source.call_id == self._call_id and source.generation == self.revision().generation:
            self._settle_input(candidate)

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
            return None
        self._reserve(candidate.turn_id)
        observation = result.observation
        if observation is None:
            raise ValueError("routine observation is missing")
        if self._address_handler is not None and (
            observation.street_number or observation.street_name or observation.city
        ):
            self._address_handler()
        self._turns.append(
            ObservedTurn(
                candidate.turn_id,
                candidate.event_ids,
                candidate.uncertain or candidate.turn_id in self._overlapped,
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
            )
        )
        self._settled.add(candidate.turn_id)
        self._unavailable.discard(candidate.turn_id)
        self._stale.discard(candidate.turn_id)
        if (
            not candidate.uncertain
            and candidate.turn_id not in self._overlapped
            and observation.topic == "off_topic"
        ):
            self._off_topic_streak += 1
            self._off_topic_close = self._off_topic_streak >= 3
        else:
            self._off_topic_streak = 0
        self._notify()
        return None

    def _hazard(
        self, candidate: TranscriptCandidate, result: ObservationResult
    ) -> ObservationRevision | None:
        if self._escalated:
            return None
        self._escalated = True
        if self._hazard_handler is not None:
            self._hazard_handler()
        self._notify()
        revision = self.revision()
        return ObservationRevision(
            revision.generation, revision.workflow_revision + 1, revision.issue_revision
        )

    def _failed(self, candidate: TranscriptCandidate, source: ObservationInput) -> None:
        if self._escalated or candidate.turn_id in self._settled | self._resolved:
            return
        self._reserve(candidate.turn_id)
        changed = candidate.turn_id not in self._unavailable or self._off_topic_streak != 0
        self._off_topic_streak = 0
        self._unavailable.add(candidate.turn_id)
        if changed:
            if self._address_handler is not None:
                self._address_handler()
            self._notify()

    def _outdated(self, candidate: TranscriptCandidate, source: ObservationInput) -> None:
        if self._escalated or candidate.turn_id in self._settled | self._resolved:
            return
        self._reserve(candidate.turn_id)
        changed = candidate.turn_id not in self._stale or self._off_topic_streak != 0
        self._off_topic_streak = 0
        self._stale.add(candidate.turn_id)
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
        self._pending_input.clear()
        self._overlapped.clear()
        self._hazard_handler = None
        self._address_handler = None
        self._overlap_handler = None
        handler, self._close_handler = self._close_handler, None
        try:
            if handler is not None:
                handler()
        finally:
            self._notify()


class CallObservation:
    """Own the transcript observer and its call-local, non-authorizing state."""

    def __init__(
        self,
        call_id: str,
        generation: int,
        interpreter: ObservationInterpreter,
        *,
        expected_answer: Callable[[], ExpectedAnswer | None] | None = None,
        settle_seconds: float = 0.75,
    ) -> None:
        self.state = ObservationState(call_id, generation)
        self._started = False
        self._running = False
        self._closed = False
        self._observer = LiveTranscriptObserver(
            call_id,
            interpreter,
            self.state,
            self.state.revision,
            expected_answer=expected_answer,
            input_pending=self.state.input_pending,
            settle_seconds=settle_seconds,
        )

    def feed(self, event: dict[str, Any]) -> None:
        if self._closed:
            raise RuntimeError("call observation is closed")
        self._observer.feed(event)

    async def run(self) -> None:
        if self._started or self._closed:
            raise RuntimeError("call observation cannot be started")
        self._started = True
        self._running = True
        try:
            await self._observer.run()
        finally:
            self._running = False

    async def close(self) -> None:
        if self._closed:
            return
        if self._running:
            raise RuntimeError("call observation must be stopped before closing")
        self._closed = True
        try:
            await self._observer.close()
        finally:
            await self.state.close()
