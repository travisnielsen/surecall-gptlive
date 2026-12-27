from __future__ import annotations

import asyncio
from collections import deque
from typing import Protocol

from .semantic import (
    ObservationInput,
    ObservationResult,
    SemanticInferenceError,
)
from .transcript import TranscriptCandidate


class ObservationInterpreter(Protocol):
    async def interpret(self, source: ObservationInput) -> ObservationResult: ...


class ObservationSink(Protocol):
    async def observed(self, candidate: TranscriptCandidate, result: ObservationResult) -> None: ...

    async def unavailable(
        self, candidate: TranscriptCandidate, source: ObservationInput
    ) -> None: ...


class ObservationQueueFull(RuntimeError):
    pass


class ObservationDispatcher:
    def __init__(
        self,
        interpreter: ObservationInterpreter,
        sink: ObservationSink,
        *,
        max_turns: int = 16,
        max_in_flight: int = 2,
    ) -> None:
        if not 1 <= max_turns <= 256 or not 1 <= max_in_flight <= 16:
            raise ValueError("invalid semantic observation limits")
        self._interpreter = interpreter
        self._sink = sink
        self._max_in_flight = max_in_flight
        self._max_turns = max_turns
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=max_turns)
        self._pending: dict[str, tuple[TranscriptCandidate, ObservationInput]] = {}
        self._finalized: set[str] = set()
        self._final_order: deque[str] = deque()
        self._completed: dict[
            str, tuple[TranscriptCandidate, ObservationInput, ObservationResult | None, bool]
        ] = {}
        self._delivery_lock = asyncio.Lock()

    def submit(self, candidate: TranscriptCandidate, source: ObservationInput) -> None:
        if (
            candidate.turn_id != source.turn_id
            or candidate.event_ids != source.transcript_event_ids
            or candidate.text != source.utterance
        ):
            raise ValueError("candidate and source provenance do not match")
        if candidate.turn_id in self._finalized:
            raise ValueError("cannot replace a final transcript candidate")
        if candidate.final:
            if len(self._finalized) >= 8192:
                raise ObservationQueueFull("semantic turn limit exceeded")
            if len(self._final_order) >= self._max_turns:
                raise ObservationQueueFull("semantic result backlog is full")
        pending = self._pending.get(candidate.turn_id)
        if pending is None:
            try:
                self._queue.put_nowait(candidate.turn_id)
            except asyncio.QueueFull:
                raise ObservationQueueFull("semantic observation queue is full") from None
        self._pending[candidate.turn_id] = (candidate, source)
        if candidate.final:
            self._finalized.add(candidate.turn_id)
            self._final_order.append(candidate.turn_id)

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            for _ in range(self._max_in_flight):
                group.create_task(self._run_worker())

    async def _run_worker(self) -> None:
        while True:
            turn_id = await self._queue.get()
            candidate, source = self._pending.pop(turn_id)
            try:
                result = await self._interpreter.interpret(source)
            except SemanticInferenceError:
                if candidate.final:
                    await self._complete(candidate, source, None, False)
                else:
                    await self._sink.unavailable(candidate, source)
            else:
                if result.source != source:
                    raise RuntimeError("semantic result provenance does not match request")
                hazard = result.hazard_evidence is not None or (
                    result.observation is not None and result.observation.safety == "danger"
                )
                if hazard:
                    await self._sink.observed(candidate, result)
                if candidate.final:
                    await self._complete(candidate, source, result, hazard)

    async def _complete(
        self,
        candidate: TranscriptCandidate,
        source: ObservationInput,
        result: ObservationResult | None,
        hazard_delivered: bool,
    ) -> None:
        async with self._delivery_lock:
            self._completed[candidate.turn_id] = (candidate, source, result, hazard_delivered)
            while self._final_order and self._final_order[0] in self._completed:
                turn_id = self._final_order.popleft()
                completed, completed_source, observation, delivered = self._completed.pop(turn_id)
                if observation is None:
                    await self._sink.unavailable(completed, completed_source)
                elif not delivered:
                    await self._sink.observed(completed, observation)

    def clear(self) -> None:
        self._pending.clear()
        self._finalized.clear()
        self._final_order.clear()
        self._completed.clear()
        while not self._queue.empty():
            self._queue.get_nowait()
