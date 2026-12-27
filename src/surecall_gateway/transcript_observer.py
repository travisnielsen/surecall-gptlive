from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .observation_dispatch import ObservationDispatcher, ObservationInterpreter, ObservationSink
from .semantic import ExpectedAnswer, ObservationInput
from .transcript import TranscriptAssembler, TranscriptCandidate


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
        settle_seconds: float = 0.75,
        max_pending_turns: int = 16,
    ) -> None:
        if not call_id.strip() or len(call_id) > 128 or settle_seconds <= 0:
            raise ValueError("invalid transcript observer configuration")
        self._call_id = call_id
        self._revisions = revisions
        self._expected_answer = expected_answer
        self._input_pending = input_pending
        self._settle_seconds = settle_seconds
        self._assembler = TranscriptAssembler(detect_late_overlap=True)
        self._dispatcher = ObservationDispatcher(interpreter, sink, max_turns=max_pending_turns)
        self._updated = asyncio.Event()
        self._turn_revisions: dict[str, ObservationRevision] = {}
        self._turn_expected_answers: dict[str, ExpectedAnswer | None] = {}

    def feed(self, event: dict[str, Any]) -> None:
        candidates = self._assembler.feed(event)
        for candidate in candidates:
            self._submit(candidate)
        if candidates:
            self._updated.set()

    def _submit(self, candidate: TranscriptCandidate) -> None:
        revision = self._turn_revisions.get(candidate.turn_id)
        if revision is None:
            revision = self._revisions()
            self._turn_revisions[candidate.turn_id] = revision
            self._turn_expected_answers[candidate.turn_id] = (
                self._expected_answer() if self._expected_answer is not None else None
            )
        if (
            not candidate.final or not candidate.boundary_inferred
        ) and self._input_pending is not None:
            self._input_pending(candidate)
        self._dispatcher.submit(
            candidate,
            ObservationInput(
                call_id=self._call_id,
                turn_id=candidate.turn_id,
                transcript_event_ids=candidate.event_ids,
                generation=revision.generation,
                workflow_revision=revision.workflow_revision,
                issue_revision=revision.issue_revision,
                utterance=candidate.text,
                expected_answer=self._turn_expected_answers[candidate.turn_id],
            ),
        )
        if candidate.final:
            del self._turn_revisions[candidate.turn_id]
            del self._turn_expected_answers[candidate.turn_id]

    async def _flush_when_idle(self) -> None:
        while True:
            await self._updated.wait()
            self._updated.clear()
            while True:
                try:
                    await asyncio.wait_for(self._updated.wait(), timeout=self._settle_seconds)
                except TimeoutError:
                    break
                self._updated.clear()
            candidate = self._assembler.flush()
            if candidate is not None:
                self._submit(candidate)

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            group.create_task(self._dispatcher.run())
            group.create_task(self._flush_when_idle())

    async def close(self) -> None:
        self._assembler.clear()
        self._dispatcher.clear()
        self._turn_revisions.clear()
        self._turn_expected_answers.clear()
