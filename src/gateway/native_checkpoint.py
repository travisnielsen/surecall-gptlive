from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from typing import Any, Protocol

from .call_context import CustomerAddress, OpenOrder
from .call_observer import (
    CallObserverError,
    CallObserverFailureReason,
    ExpectedAnswer,
    ObservationContext,
    ObservationInput,
    ObservationResult,
    without_question_decisions,
)
from .observation_fence import ObservationRevision
from .transcript import (
    ConversationEntry,
    ConversationTranscript,
    TranscriptCandidate,
    TranscriptError,
)

logger = logging.getLogger(__name__)

_RECOVERABLE_ASSESSMENTS = frozenset({
    CallObserverFailureReason.EVIDENCE,
    CallObserverFailureReason.QUESTION_PROVENANCE,
    CallObserverFailureReason.CALLER_PROVENANCE,
    CallObserverFailureReason.CLOSING_PROVENANCE,
})


def _question_recovery_source(source: ObservationInput) -> ObservationInput | None:
    conversation = source.conversation
    fresh = set(source.transcript_event_ids)
    index = next((
        index for index in range(len(conversation) - 1, -1, -1)
        if conversation[index].role == "caller"
        and fresh.intersection(conversation[index].event_ids)
    ), None)
    if index is None:
        return None

    def current(entry: ConversationEntry) -> bool:
        return (
            entry.generation == source.generation and entry.issue_revision == source.issue_revision
            and source.request_revision <= entry.workflow_revision <= source.workflow_revision
            and entry.start_ms is not None and entry.end_ms is not None
        )

    def preceding(entry: ConversationEntry) -> bool:
        return (
            entry.role == "assistant" and current(entry)
            and entry.end_ms is not None and reply.start_ms is not None
            and entry.end_ms < reply.start_ms
        )

    reply = conversation[index]
    if not current(reply):
        return None
    first = index
    while (
        first > 0 and conversation[first - 1].role == "caller"
        and current(conversation[first - 1])
        and set(conversation[first - 1].event_ids) <= fresh
    ):
        first -= 1
    replies = conversation[first:index + 1]
    if any(not set(entry.event_ids) <= fresh for entry in replies):
        return None
    reply = replies[0]
    before = first
    while before > 0 and preceding(conversation[before - 1]):
        before -= 1
    questions = conversation[before:first]
    if not questions:
        return None
    return replace(
        source, utterance="".join(entry.text for entry in replies),
        transcript_event_ids=tuple(
            identifier for entry in replies for identifier in entry.event_ids
        ),
        conversation=(*questions, *replies),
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

    async def _recover_assessment(
        self, source: ObservationInput, focused: ObservationInput
    ) -> ObservationResult:
        logger.debug("Retrying focused question assessment: call=%s turn=%s",
                     source.call_id, source.turn_id)
        try:
            async with asyncio.timeout(8):
                result = await self._interpreter.interpret(focused)
        except TimeoutError:
            raise CallObserverError(
                "Focused question assessment timed out", reason=CallObserverFailureReason.TIMEOUT,
            ) from None
        return replace(result, source=source)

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
            retried = False
            try:
                result = await self._interpreter.interpret(source)
            except CallObserverError as error:
                focused = _question_recovery_source(source)
                if (
                    error.reason not in _RECOVERABLE_ASSESSMENTS or focused is None
                    or identifier != self._latest
                ):
                    raise
                logger.warning(
                    "Recovering checkpoint assessment internally: call=%s turn=%s reason=%s",
                    source.call_id, source.turn_id, error.reason,
                )
                retried = True
                result = await self._recover_assessment(source, focused)
            observation = result.observation
            if (
                not retried and observation is not None and observation.safety != "danger"
                and result.hazard_evidence is None and identifier == self._latest
                and (result.recovery_reason is not None or (
                    result.question_event_ids and observation.question_assessment is None
                    and (
                        observation.safety == "no_danger"
                        or observation.review_decision == "approve"
                        or observation.sms_decision is not None
                        or (result.close_basis == "question"
                            and observation.close_decision is not None)
                    )
                ))
                and (focused := _question_recovery_source(source)) is not None
            ):
                retried = True
                logger.debug("Retrying missing question meaning: call=%s turn=%s",
                             source.call_id, source.turn_id)
                try:
                    retry = await self._recover_assessment(source, focused)
                except (CallObserverError, TimeoutError):
                    logger.warning("Question meaning retry unavailable: call=%s turn=%s",
                                   source.call_id, source.turn_id)
                    retry = None
                if retry is not None and (
                    retry.hazard_evidence is not None
                    or (retry.observation is not None and retry.observation.safety == "danger")
                ):
                    result = retry
                elif (
                    retry is not None and retry.observation is not None
                    and retry.observation.question_assessment is not None
                ):
                    result = replace(retry, observation=observation.model_copy(update={
                        "question_assessment": retry.observation.question_assessment,
                        "safety": retry.observation.safety,
                        "safety_evidence": retry.observation.safety_evidence,
                        "review_decision": retry.observation.review_decision,
                        "sms_decision": retry.observation.sms_decision,
                        "close_decision": retry.observation.close_decision,
                    }))
                else:
                    logger.warning("Question meaning remains unresolved: call=%s turn=%s",
                                   source.call_id, source.turn_id)
                    result = replace(
                        result,
                        observation=without_question_decisions(
                            observation, question_close=result.close_basis == "question",
                        ),
                        question_event_ids=(), question_end_ms=None,
                        close_basis=(
                            None if result.close_basis == "question" else result.close_basis
                        ),
                        close_evidence=None if result.close_basis == "question"
                        else result.close_evidence,
                        answer_start_ms=None, answer_end_ms=None,
                    )
            if (
                retried and result.observation is not None
                and result.hazard_evidence is None and result.observation.safety != "danger"
                and (result.observation.question_assessment is None
                     or not result.question_event_ids or result.recovery_reason is not None)
            ):
                logger.warning("Focused question recovery did not establish usable evidence: "
                               "call=%s turn=%s", source.call_id, source.turn_id)
                result = replace(
                    result,
                    observation=without_question_decisions(
                        result.observation, question_close=result.close_basis == "question",
                    ),
                    question_event_ids=(), question_end_ms=None,
                    close_basis=(
                        None if result.close_basis == "question" else result.close_basis
                    ),
                    close_evidence=(
                        None if result.close_basis == "question" else result.close_evidence
                    ),
                    recovery_reason=None,
                )
            danger = result.hazard_evidence is not None or (
                result.observation is not None and result.observation.safety == "danger"
            )
            # Only a newer delegation supersedes: trailing transcript fragments are routine.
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
