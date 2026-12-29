from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Protocol, runtime_checkable

from .semantic import (
    ObservationInput,
    ObservationResult,
    SemanticInferenceError,
)
from .transcript import TranscriptCandidate

logger = logging.getLogger(__name__)


class ObservationInterpreter(Protocol):
    async def interpret(self, source: ObservationInput) -> ObservationResult: ...


@runtime_checkable
class BatchObservationInterpreter(Protocol):
    async def interpret_batch(
        self, sources: tuple[ObservationInput, ...]
    ) -> tuple[ObservationResult, ...]: ...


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
        self._queued_at: dict[str, float] = {}
        self._finalized: set[str] = set()
        self._final_order: deque[str] = deque()
        self._completed: dict[
            str, tuple[TranscriptCandidate, ObservationInput, ObservationResult | None, bool]
        ] = {}
        self._delivery_lock = asyncio.Lock()
        self._in_flight: dict[ObservationInput, asyncio.Future[ObservationResult | None]] = {}
        self._results: dict[str, tuple[ObservationInput, ObservationResult | None]] = {}
        self._latest_sources: dict[str, ObservationInput] = {}
        self._attached_finals: dict[ObservationInput, TranscriptCandidate] = {}
        self._delivered: set[str] = set()
        self.attempts = 0
        self.scheduled = 0
        self.periodic = 0
        self.reused = 0
        self.coalesced = 0
        self.failed = 0
        self.final_deliveries = 0
        self.routine_attempts = 0
        self._batch_result: (
            tuple[tuple[ObservationInput, ...], tuple[ObservationResult, ...]] | None
        ) = None
        self._latest_batch_sources: tuple[ObservationInput, ...] | None = None
        self._batch_in_flight: dict[
            tuple[ObservationInput, ...], asyncio.Future[tuple[ObservationResult, ...] | None]
        ] = {}

    async def request_batch(
        self, sources: tuple[ObservationInput, ...]
    ) -> tuple[ObservationResult, ...]:
        if not sources or len(sources) > self._max_turns:
            raise SemanticInferenceError("checkpoint batch size is unavailable")
        if self._batch_result is not None and self._batch_result[0] == sources:
            self.reused += 1
            return self._batch_result[1]
        pending = self._batch_in_flight.get(sources)
        if pending is not None:
            self.reused += 1
            result = await asyncio.shield(pending)
            if result is None:
                raise SemanticInferenceError("shared checkpoint inference failed")
            return result
        if not isinstance(self._interpreter, BatchObservationInterpreter):
            raise SemanticInferenceError("checkpoint batch interpreter is unavailable")
        future: asyncio.Future[tuple[ObservationResult, ...] | None] = (
            asyncio.get_running_loop().create_future()
        )
        self._batch_in_flight[sources] = future
        self._latest_batch_sources = sources
        self.attempts += 1
        self.routine_attempts += 1
        started_at = time.monotonic()
        logger.debug(
            "Routine checkpoint inference started: call=%s turns=%s episodes=%d",
            sources[0].call_id, ",".join(item.turn_id for item in sources), len(sources),
        )
        try:
            result = await self._interpreter.interpret_batch(sources)
            if tuple(item.source for item in result) != sources:
                raise RuntimeError("checkpoint result provenance does not match request")
            if self._latest_batch_sources == sources:
                self._batch_result = sources, result
            logger.debug(
                "Routine checkpoint inference parsed: call=%s episodes=%d duration_ms=%.1f",
                sources[0].call_id, len(result), (time.monotonic() - started_at) * 1000,
            )
            future.set_result(result)
            return result
        except SemanticInferenceError as error:
            self.failed += 1
            logger.warning(
                "Routine checkpoint inference unavailable: call=%s turns=%s reason=%s "
                "duration_ms=%.1f",
                sources[0].call_id, ",".join(item.turn_id for item in sources), error.reason,
                (time.monotonic() - started_at) * 1000,
            )
            raise
        finally:
            self._batch_in_flight.pop(sources, None)
            if not future.done():
                future.set_result(None)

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
        if candidate.final and pending is None and source in self._in_flight:
            self.scheduled += 1
            self._attached_finals[source] = candidate
            self._finalized.add(candidate.turn_id)
            self._final_order.append(candidate.turn_id)
            self.reused += 1
            logger.debug(
                "Semantic inference reused: call=%s turn=%s reason=in_flight_final",
                source.call_id,
                source.turn_id,
            )
            return
        if pending is None:
            try:
                self._queue.put_nowait(candidate.turn_id)
            except asyncio.QueueFull:
                raise ObservationQueueFull("semantic observation queue is full") from None
            self._queued_at[candidate.turn_id] = time.monotonic()
        self._pending[candidate.turn_id] = (candidate, source)
        self.scheduled += 1
        if not candidate.final:
            self.periodic += 1
        if pending is not None:
            self.coalesced += 1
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
            queued_at = self._queued_at.pop(turn_id)
            logger.debug(
                "Semantic checkpoint dispatched: call=%s turn=%s checkpoint=%s reason=%s "
                "queue_ms=%.1f",
                source.call_id,
                source.turn_id,
                source.checkpoint or "unknown",
                "stable"
                if candidate.final and candidate.boundary_inferred
                else "boundary"
                if candidate.final
                else "periodic",
                (time.monotonic() - queued_at) * 1000,
            )
            result = await self._interpret(source)
            candidate = self._attached_finals.pop(source, candidate)
            if result is None:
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
            if candidate.final:
                self._delivered.add(turn_id)
                self._results.pop(turn_id, None)
                self._latest_sources.pop(turn_id, None)

    async def _interpret(self, source: ObservationInput) -> ObservationResult | None:
        cached = self._results.get(source.turn_id)
        if cached is not None and cached[0] == source:
            self.reused += 1
            logger.debug(
                "Semantic inference reused: call=%s turn=%s reason=completed",
                source.call_id,
                source.turn_id,
            )
            return cached[1]
        running = self._in_flight.get(source)
        if running is not None:
            self.reused += 1
            return await asyncio.shield(running)
        future: asyncio.Future[ObservationResult | None] = (
            asyncio.get_running_loop().create_future()
        )
        self._in_flight[source] = future
        self._latest_sources[source.turn_id] = source
        self.attempts += 1
        started_at = time.monotonic()
        logger.debug(
            "Semantic interpreter attempt started: call=%s turn=%s checkpoint=%s",
            source.call_id,
            source.turn_id,
            source.checkpoint or "unknown",
        )
        try:
            try:
                result = await self._interpreter.interpret(source)
            except SemanticInferenceError as error:
                self.failed += 1
                logger.warning(
                    "Semantic inference unavailable: call=%s turn=%s checkpoint=%s purpose=%s "
                    "reason=%s duration_ms=%.1f",
                    source.call_id, source.turn_id, source.checkpoint or "unknown", source.purpose,
                    error.reason, (time.monotonic() - started_at) * 1000,
                )
                result = None
            if result is not None and result.source != source:
                raise RuntimeError("semantic result provenance does not match request")
            if result is not None:
                logger.debug(
                    "Semantic inference parsed: call=%s turn=%s purpose=%s duration_ms=%.1f",
                    source.call_id, source.turn_id, source.purpose,
                    (time.monotonic() - started_at) * 1000,
                )
            if (
                source.turn_id not in self._delivered
                and self._latest_sources.get(source.turn_id) == source
            ):
                self._results[source.turn_id] = (source, result)
            future.set_result(result)
            return result
        finally:
            self._in_flight.pop(source, None)
            if not future.done():
                future.cancel()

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
                self.final_deliveries += 1

    def clear(self) -> None:
        self._batch_result = None
        self._latest_batch_sources = None
        self._batch_in_flight.clear()
        self._pending.clear()
        self._queued_at.clear()
        self._finalized.clear()
        self._final_order.clear()
        self._completed.clear()
        self._results.clear()
        self._latest_sources.clear()
        self._attached_finals.clear()
        self._in_flight.clear()
        self._delivered.clear()
        while not self._queue.empty():
            self._queue.get_nowait()
