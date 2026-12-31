from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from typing import Any, Protocol

from .call_context import CustomerAddress, OpenOrder
from .call_observer import (
    CallObserverError,
    ExpectedAnswer,
    ObservationContext,
    ObservationInput,
    ObservationResult,
)
from .observation_fence import ObservationRevision
from .transcript import (
    ConversationEntry,
    ConversationTranscript,
    TranscriptCandidate,
    TranscriptError,
)


class ObservationInterpreter(Protocol):
    async def interpret(self, source: ObservationInput) -> ObservationResult: ...


class ObservationSink(Protocol):
    async def observed(self, candidate: TranscriptCandidate, result: ObservationResult) -> None: ...

    async def unavailable(
        self, candidate: TranscriptCandidate, source: ObservationInput
    ) -> None: ...


class NativeCheckpointObserver:
    """Accumulate native fragments; only a client delegation requests interpretation."""

    def __init__(
        self,
        call_id: str,
        interpreter: ObservationInterpreter,
        sink: ObservationSink,
        revisions: Callable[[], ObservationRevision],
        *,
        expected_answer: Callable[[], ExpectedAnswer | None] | None = None,
        context: Callable[[], ObservationContext] | None = None,
    ) -> None:
        self._call_id = call_id
        self._interpreter = interpreter
        self._sink = sink
        self._revisions = revisions
        self._expected_answer = expected_answer
        self._context = context
        self._conversation = ConversationTranscript()
        self._entry: ConversationEntry | None = None
        self._sequence = 0
        self._signatures: set[tuple[str, int, int, str]] = set()
        self._events: dict[str, tuple[str, int, int, str]] = {}
        self._caller_ids: set[str] = set()
        self._packets: dict[str, tuple[TranscriptCandidate, ObservationInput]] = {}
        self._latest: str | None = None
        self._active = 0
        self.input_version = 0
        self.last_input_at: float | None = None
        self.last_result: ObservationResult | None = None

    def _feed(self, event: dict[str, Any], *, caller: bool) -> None:
        text, start, end = event.get("delta"), event.get("start_ms"), event.get("end_ms")
        identifier = event.get("event_id")
        if (
            not isinstance(text, str) or len(text) > 1024
            or type(start) is not int or type(end) is not int or start < 0 or end < start
            or (identifier is not None and (
                not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 128
            ))
        ):
            raise TranscriptError("invalid native transcript fragment")
        role = "caller" if caller else "assistant"
        signature = (role, start, end, text)
        if identifier is not None and identifier in self._events:
            if self._events[identifier] != signature:
                raise TranscriptError("native transcript event ID was reused")
            return
        if signature in self._signatures:
            return
        if len(self._signatures) >= 8192:
            raise TranscriptError("native transcript event limit exceeded")
        self._sequence += 1
        identifier = identifier or f"native-{self._sequence}"
        if identifier in self._events:
            raise TranscriptError("native transcript event ID collision")
        self._events[identifier] = signature
        self._signatures.add(signature)
        if not text.strip() and (self._entry is None or self._entry.role != role):
            return
        revision = self._revisions()
        if (
            self._entry is None or self._entry.role != role
            or self._entry.generation != revision.generation
            or self._entry.workflow_revision != revision.workflow_revision
            or self._entry.issue_revision != revision.issue_revision
        ):
            self._entry = ConversationEntry(
                role, f"stream-{self._sequence}", (identifier,), text,
                revision.generation, revision.workflow_revision, revision.issue_revision,
                start, end,
            )
        else:
            self._entry = replace(
                self._entry, event_ids=(*self._entry.event_ids, identifier),
                text=self._entry.text + text, end_ms=end,
            )
        self._conversation.retain(self._entry)
        if caller:
            self._caller_ids.add(identifier)
            self.input_version += 1
            self.last_input_at = time.monotonic()

    def feed(self, event: dict[str, Any]) -> None:
        self._feed(event, caller=True)

    def feed_output(self, event: dict[str, Any]) -> None:
        self._feed(event, caller=False)

    def prepare_checkpoint(self, identifier: str) -> str | None:
        self._latest = identifier
        conversation = self._conversation.snapshot()
        callers = [
            entry for entry in conversation
            if entry.role == "caller" and set(entry.event_ids) & self._caller_ids
        ]
        self._entry = None
        if not callers:
            return None
        revision = self._revisions()
        context = self._context() if self._context else ObservationContext()
        turn_id = "checkpoint-" + sha256(identifier.encode()).hexdigest()[:24]
        ids = tuple(value for entry in callers for value in entry.event_ids)
        text = "".join(entry.text for entry in callers)
        candidate = TranscriptCandidate(
            turn_id, ids, text, True, False, False, callers[0].start_ms, callers[-1].end_ms,
        )
        source = ObservationInput(
            self._call_id, turn_id, ids, revision.generation, revision.workflow_revision,
            revision.issue_revision, text,
            expected_answer=self._expected_answer() if self._expected_answer else None,
            checkpoint=context.checkpoint, question_sequence=context.question_sequence,
            conversation=conversation, request_revision=context.request_revision,
            workflow_context=context.workflow_context,
        )
        if identifier not in self._packets and len(self._packets) >= 128:
            raise TranscriptError("native delegation backlog exceeded")
        self._packets[identifier] = candidate, source
        return turn_id

    async def checkpoint(
        self, identifier: str, *, reference_address: CustomerAddress | None = None,
        reference_orders: tuple[OpenOrder, ...] | None = None,
        issue_description: str | None = None,
    ) -> bool:
        if identifier == self._latest:
            self.prepare_checkpoint(identifier)
        packet = self._packets.pop(identifier, None)
        if packet is None:
            return False
        candidate, source = packet
        source = replace(
            source, reference_address=reference_address, reference_orders=reference_orders,
            current_issue_description=issue_description,
        )
        self._active += 1
        try:
            result = await self._interpreter.interpret(source)
            danger = result.hazard_evidence is not None or (
                result.observation is not None and result.observation.safety == "danger"
            )
            if identifier != self._latest and not danger:
                return False
            if result.answer_start_ms is not None:
                candidate = replace(
                    candidate, start_ms=result.answer_start_ms, end_ms=result.answer_end_ms,
                )
            await self._sink.observed(candidate, result)
            self.last_result = result
            self._caller_ids.difference_update(candidate.event_ids)
            return True
        except CallObserverError:
            if identifier == self._latest:
                await self._sink.unavailable(candidate, source)
            raise
        finally:
            self._active -= 1

    @property
    def routine_pending(self) -> bool:
        return bool(self._active or self._packets)

    async def close(self) -> None:
        self._conversation.clear()
        self._entry = None
        self._events.clear()
        self._signatures.clear()
        self._caller_ids.clear()
        self._packets.clear()
        self.last_result = None
