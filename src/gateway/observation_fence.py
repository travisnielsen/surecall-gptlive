from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from .call_observer import ObservationInput, ObservationResult
from .transcript import TranscriptCandidate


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


ObservationHandler = Callable[[TranscriptCandidate, ObservationResult], ObservationRevision | None]
UnavailableHandler = Callable[[TranscriptCandidate, ObservationInput], None]


class ObservationFence:
    def __init__(
        self,
        call_id: str,
        revision: ObservationRevision,
        *,
        on_observation: ObservationHandler,
        on_hazard: ObservationHandler,
        on_unavailable: UnavailableHandler,
        on_stale: UnavailableHandler,
    ) -> None:
        if not call_id.strip() or len(call_id) > 128:
            raise ValueError("invalid call ID")
        self._call_id = call_id
        self._revision = revision
        self._on_observation = on_observation
        self._on_hazard = on_hazard
        self._on_unavailable = on_unavailable
        self._on_stale = on_stale
        self._closed = False
        self._lock = asyncio.Lock()

    def revision(self) -> ObservationRevision:
        return self._revision

    def _checked_revision(self, workflow_revision: int, issue_revision: int) -> ObservationRevision:
        if (
            type(workflow_revision) is not int
            or type(issue_revision) is not int
            or workflow_revision < self._revision.workflow_revision
            or issue_revision < self._revision.issue_revision
        ):
            raise ValueError("invalid or decreasing observation revisions")
        return ObservationRevision(self._revision.generation, workflow_revision, issue_revision)

    def _accept_handler_revision(self, revision: ObservationRevision | None) -> None:
        if revision is None:
            return
        if revision.generation != self._revision.generation:
            raise ValueError("observation handler cannot change call generation")
        self._revision = self._checked_revision(revision.workflow_revision, revision.issue_revision)

    async def transition(
        self,
        expected: ObservationRevision,
        workflow_revision: int,
        issue_revision: int,
        apply: Callable[[], None],
    ) -> None:
        async with self._lock:
            if self._closed:
                raise RuntimeError("call observation fence is closed")
            if expected != self._revision:
                raise ValueError("stale observation transition")
            revision = self._checked_revision(workflow_revision, issue_revision)
            if revision == self._revision:
                raise ValueError("observation transition must advance the revision")
            apply()
            self._revision = revision

    async def observed(self, candidate: TranscriptCandidate, result: ObservationResult) -> None:
        async with self._lock:
            source = result.source
            if (
                self._closed
                or source.call_id != self._call_id
                or source.generation != self._revision.generation
            ):
                return
            if result.hazard_evidence is not None or (
                result.observation is not None and result.observation.safety == "danger"
            ):
                self._accept_handler_revision(self._on_hazard(candidate, result))
            elif result.observation is None:
                self._on_unavailable(candidate, source)
            elif (
                source.workflow_revision == self._revision.workflow_revision
                and source.issue_revision == self._revision.issue_revision
            ):
                self._accept_handler_revision(self._on_observation(candidate, result))
            else:
                self._on_stale(candidate, source)

    async def unavailable(self, candidate: TranscriptCandidate, source: ObservationInput) -> None:
        async with self._lock:
            if (
                not self._closed
                and source.call_id == self._call_id
                and source.generation == self._revision.generation
            ):
                self._on_unavailable(candidate, source)

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
