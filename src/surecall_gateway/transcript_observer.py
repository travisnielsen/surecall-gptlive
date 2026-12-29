from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from .observation_dispatch import ObservationDispatcher, ObservationInterpreter, ObservationSink
from .semantic import ExpectedAnswer, ObservationContext, ObservationInput, SemanticInferenceError
from .transcript import (
    ConversationEntry,
    ConversationTranscript,
    TranscriptAssembler,
    TranscriptCandidate,
    TranscriptError,
)

_HAZARD_CHECK_SECONDS = 1.0
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ObservationRevision:
    generation: int
    workflow_revision: int
    issue_revision: int

    def __post_init__(self) -> None:
        if any(
            type(value) is not int or value < 0
            for value in (self.generation, self.workflow_revision, self.issue_revision)
        ):
            raise ValueError("invalid observation revision")


class LiveTranscriptObserver:
    def __init__(
        self,
        call_id: str,
        interpreter: ObservationInterpreter,
        sink: ObservationSink,
        revisions: Callable[[], ObservationRevision],
        *,
        expected_answer: Callable[[], ExpectedAnswer | None] | None = None,
        input_pending: Callable[[TranscriptCandidate], None] | None = None,
        context: Callable[[], ObservationContext] | None = None,
        settle_seconds: float = 0.75,
        max_pending_turns: int = 16,
        checkpoint_mode: bool = False,
        batch_pending: Callable[[tuple[TranscriptCandidate, ...], bool], None] | None = None,
    ) -> None:
        if not call_id.strip() or len(call_id) > 128 or settle_seconds <= 0:
            raise ValueError("invalid transcript observer configuration")
        self._call_id = call_id
        self._sink = sink
        self._checkpoint_mode = checkpoint_mode
        self._batch_pending = batch_pending
        self._conversation = ConversationTranscript()
        self._output_assembler = TranscriptAssembler()
        self._ready: dict[str, tuple[TranscriptCandidate, ObservationInput]] = {}
        self._stable = asyncio.Event()
        self._stable.set()
        self._checkpoint_lock = asyncio.Lock()
        self.input_version = 0
        self._input_identity: tuple[str, tuple[str, ...], str] | None = None
        self._revisions = revisions
        self._expected_answer = expected_answer
        self._input_pending = input_pending
        self._context = context
        self._settle_seconds = settle_seconds
        self._assembler = TranscriptAssembler(detect_late_overlap=True)
        self._dispatcher = ObservationDispatcher(interpreter, sink, max_turns=max_pending_turns)
        self._updated = asyncio.Event()
        self._turn_revisions: dict[str, ObservationRevision] = {}
        self._turn_expected_answers: dict[str, ExpectedAnswer | None] = {}
        self._turn_contexts: dict[str, ObservationContext] = {}
        self._latest: tuple[TranscriptCandidate, ObservationInput] | None = None
        self._last_input_at = 0.0
        self._next_hazard_at = 0.0
        self._last_checked: ObservationInput | None = None

    def feed(self, event: dict[str, Any]) -> None:
        candidates = self._assembler.feed(event)
        for candidate in candidates:
            self._submit(candidate)
        if candidates:
            self._updated.set()

    def feed_output(self, event: dict[str, Any]) -> None:
        revision = self._revisions()
        for candidate in self._output_assembler.feed(event):
            self._conversation.retain(ConversationEntry(
                "assistant", candidate.turn_id, candidate.event_ids, candidate.text,
                revision.generation, revision.workflow_revision, revision.issue_revision,
                candidate.start_ms, candidate.end_ms,
            ))

    async def checkpoint(self) -> bool:
        async with self._checkpoint_lock:
            await asyncio.wait_for(self._stable.wait(), timeout=5)
            pending = tuple(self._ready.values())
            if not pending:
                return False
            candidates = tuple(item[0] for item in pending)
            if self._batch_pending is not None:
                self._batch_pending(candidates, True)
            try:
                conversation = self._conversation.snapshot()
                sources = tuple(
                    replace(source, conversation=conversation, purpose="routine")
                    for _, source in pending
                )
                results = await self._dispatcher.request_batch(sources)
            except (TranscriptError, SemanticInferenceError):
                for candidate, source in pending:
                    await self._sink.unavailable(candidate, source)
                raise
            else:
                # All episodes remain pending until the complete validated batch is applied.
                for candidate, result in zip((item[0] for item in pending), results, strict=True):
                    await self._sink.observed(candidate, result)
                return True
            finally:
                for candidate, _ in pending:
                    self._ready.pop(candidate.turn_id, None)
                if self._batch_pending is not None:
                    self._batch_pending(candidates, False)

    @property
    def routine_pending(self) -> bool:
        return bool(self._ready) or self._latest is not None

    def _submit(self, candidate: TranscriptCandidate) -> None:
        identity = candidate.turn_id, candidate.event_ids, candidate.text
        if identity != self._input_identity:
            self.input_version += 1
            self._input_identity = identity
        revision = self._turn_revisions.get(candidate.turn_id)
        if revision is None:
            revision = self._revisions()
            self._turn_revisions[candidate.turn_id] = revision
            self._turn_expected_answers[candidate.turn_id] = (
                self._expected_answer() if self._expected_answer is not None else None
            )
            self._turn_contexts[candidate.turn_id] = (
                self._context() if self._context is not None else ObservationContext()
            )
        self._conversation.retain(ConversationEntry(
            "caller", candidate.turn_id, candidate.event_ids, candidate.text,
            revision.generation, revision.workflow_revision, revision.issue_revision,
            candidate.start_ms, candidate.end_ms,
        ))
        try:
            conversation = self._conversation.snapshot()
            context_available = True
        except TranscriptError:
            conversation = ()
            context_available = False
            logger.warning("Conversation context unavailable: call=%s", self._call_id)
        if (
            not candidate.final or not candidate.boundary_inferred
        ) and self._input_pending is not None:
            self._input_pending(candidate)
        source = ObservationInput(
            call_id=self._call_id,
            turn_id=candidate.turn_id,
            transcript_event_ids=candidate.event_ids,
            generation=revision.generation,
            workflow_revision=revision.workflow_revision,
            issue_revision=revision.issue_revision,
            utterance=candidate.text,
            expected_answer=self._turn_expected_answers[candidate.turn_id],
            checkpoint=self._turn_contexts[candidate.turn_id].checkpoint,
            question_sequence=self._turn_contexts[candidate.turn_id].question_sequence,
            conversation=conversation if self._checkpoint_mode else (),
            context_available=context_available if self._checkpoint_mode else True,
            purpose="policy" if self._checkpoint_mode else "routine",
            request_revision=self._turn_contexts[candidate.turn_id].request_revision,
        )
        if candidate.final:
            if self._checkpoint_mode:
                if len(self._ready) >= 16:
                    raise RuntimeError("routine checkpoint backlog is full")
                self._ready[candidate.turn_id] = (candidate, source)
            self._dispatcher.submit(candidate, source)
            self._latest = None
            self._last_checked = None
            self._input_identity = None
            self._stable.set()
            self._stable.set()
            del self._turn_revisions[candidate.turn_id]
            del self._turn_expected_answers[candidate.turn_id]
            del self._turn_contexts[candidate.turn_id]
        else:
            self._stable.clear()
            now = time.monotonic()
            if self._latest is None:
                self._next_hazard_at = now + _HAZARD_CHECK_SECONDS
            self._latest = (candidate, source)
            self._last_input_at = now

    async def _flush_when_idle(self) -> None:
        while True:
            await self._updated.wait()
            self._updated.clear()
            while self._latest is not None:
                deadline = min(self._last_input_at + self._settle_seconds, self._next_hazard_at)
                try:
                    await asyncio.wait_for(
                        self._updated.wait(), timeout=max(0, deadline - time.monotonic())
                    )
                except TimeoutError:
                    now = time.monotonic()
                    if now >= self._last_input_at + self._settle_seconds:
                        candidate = self._assembler.flush()
                        if candidate is not None:
                            self._submit(candidate)
                    else:
                        candidate, source = self._latest
                        if source != self._last_checked:
                            self._dispatcher.submit(candidate, source)
                            self._last_checked = source
                        self._next_hazard_at = now + _HAZARD_CHECK_SECONDS
                else:
                    self._updated.clear()

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            group.create_task(self._dispatcher.run())
            group.create_task(self._flush_when_idle())

    async def close(self) -> None:
        logger.debug(
            "Semantic scheduling summary: call=%s scheduled=%d periodic=%d attempts=%d "
            "reused=%d coalesced=%d "
            "failed=%d final_deliveries=%d routine_attempts=%d policy_attempts=%d",
            self._call_id,
            self._dispatcher.scheduled,
            self._dispatcher.periodic,
            self._dispatcher.attempts,
            self._dispatcher.reused,
            self._dispatcher.coalesced,
            self._dispatcher.failed,
            self._dispatcher.final_deliveries,
            self._dispatcher.routine_attempts,
            self._dispatcher.attempts - self._dispatcher.routine_attempts,
        )
        self._assembler.clear()
        self._output_assembler.clear()
        self._conversation.clear()
        self._ready.clear()
        self._dispatcher.clear()
        self._turn_revisions.clear()
        self._turn_expected_answers.clear()
        self._turn_contexts.clear()
        self._latest = None
        self._last_checked = None
