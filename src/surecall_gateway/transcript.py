from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class TranscriptCandidate:
    turn_id: str
    event_ids: tuple[str, ...]
    text: str = field(repr=False)
    final: bool
    uncertain: bool
    boundary_inferred: bool
    start_ms: int | None = None
    end_ms: int | None = None
    overlaps_turn_ids: tuple[str, ...] = ()


class TranscriptError(ValueError):
    """A transcript cannot be assembled without losing provenance."""


@dataclass(frozen=True, slots=True)
class ConversationEntry:
    role: Literal["caller", "assistant"]
    turn_id: str
    event_ids: tuple[str, ...]
    text: str = field(repr=False)
    generation: int
    workflow_revision: int
    issue_revision: int
    start_ms: int | None
    end_ms: int | None

    def payload(self) -> dict[str, Any]:
        return {
            "role": self.role, "turn_id": self.turn_id, "event_ids": self.event_ids,
            "text": self.text, "generation": self.generation,
            "workflow_revision": self.workflow_revision, "issue_revision": self.issue_revision,
            "start_ms": self.start_ms, "end_ms": self.end_ms,
        }


class ConversationTranscript:
    """Retain call-local speech; overflow is explicit rather than silently truncated."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], ConversationEntry] = {}
        self._overflowed = False

    def retain(self, entry: ConversationEntry) -> None:
        key = (entry.role, entry.turn_id)
        if self._overflowed:
            return
        self._entries[key] = entry
        if len(self._entries) > 256 or len(self._serialize()) > 16384:
            self._overflowed = True
            self._entries.clear()

    def _serialize(self) -> str:
        return json.dumps(
            [entry.payload() for entry in self._entries.values()],
            ensure_ascii=False, separators=(",", ":"),
        )

    def snapshot(self) -> tuple[ConversationEntry, ...]:
        if self._overflowed:
            raise TranscriptError("conversation context limit exceeded")
        return tuple(self._entries.values())

    def clear(self) -> None:
        self._entries.clear()
        self._overflowed = False


class TranscriptAssembler:
    def __init__(
        self, *, gap_ms: int = 1500, max_events: int = 8192, max_chars: int = 16384,
        detect_late_overlap: bool = False,
    ) -> None:
        if gap_ms < 0 or not 1 <= max_events <= 8192 or not 1 <= max_chars <= 16384:
            raise ValueError("invalid transcript limits")
        self._gap_ms = gap_ms
        self._max_events = max_events
        self._max_chars = max_chars
        self._events: dict[str, tuple[int, int, str]] = {}
        self._signatures: set[tuple[int, int, str]] = set()
        self._turn = 0
        self._event_sequence = 0
        self._text = ""
        self._turn_events: list[str] = []
        self._start_ms: int | None = None
        self._end_ms: int | None = None
        self._uncertain = False
        self._detect_late_overlap = detect_late_overlap
        self._final_ranges: list[tuple[str, int, int]] = []
        self._latest_final_end_ms: int | None = None
        self._overlaps_turn_ids: tuple[str, ...] = ()

    def feed(self, event: dict[str, Any]) -> tuple[TranscriptCandidate, ...]:
        text, start, end = event.get("delta"), event.get("start_ms"), event.get("end_ms")
        event_id = event.get("event_id")
        if (
            not isinstance(text, str)
            or len(text) > 1024
            or type(start) is not int
            or type(end) is not int
            or start < 0
            or end < start
            or (
                event_id is not None
                and (not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 128)
            )
        ):
            raise TranscriptError("invalid transcript delta")
        signature = (start, end, text)
        if event_id is not None and event_id in self._events:
            if self._events[event_id] != signature:
                raise TranscriptError("transcript event ID was reused")
            return ()
        if signature in self._signatures:
            if event_id is not None:
                if len(self._events) >= self._max_events:
                    raise TranscriptError("transcript event limit exceeded")
                self._events[event_id] = signature
            return ()
        if len(self._events) >= self._max_events:
            raise TranscriptError("transcript event limit exceeded")
        self._event_sequence += 1
        local_id = event_id if event_id is not None else f"local-{self._event_sequence}"
        if local_id in self._events:
            raise TranscriptError("transcript event ID collides with local provenance")
        self._events[local_id] = signature
        self._signatures.add(signature)
        output: list[TranscriptCandidate] = []
        overlaps = ()
        if self._latest_final_end_ms is not None and start < self._latest_final_end_ms:
            overlaps = tuple(
                turn_id
                for turn_id, prior_start, prior_end in self._final_ranges
                if start < prior_end and end > prior_start
            )
        if self._end_ms is not None and (
            start < self._end_ms or start - self._end_ms > self._gap_ms
        ):
            overlapping = start < self._end_ms
            previous = self._finish(uncertain=overlapping)
            if previous is not None:
                output.append(previous)
            self._uncertain = overlapping
        if overlaps:
            self._uncertain = True
            self._overlaps_turn_ids = tuple(dict.fromkeys((*self._overlaps_turn_ids, *overlaps)))
        if not self._turn_events:
            self._turn += 1
            self._start_ms = start
        if len(self._text) + len(text) > self._max_chars or len(self._turn_events) >= 256:
            raise TranscriptError("transcript candidate limit exceeded")
        self._text += text
        self._turn_events.append(local_id)
        self._end_ms = end
        if self._text.strip():
            output.append(self._snapshot(final=False))
        return tuple(output)

    def flush(self) -> TranscriptCandidate | None:
        return self._finish(uncertain=False)

    def clear(self) -> None:
        self._events.clear()
        self._signatures.clear()
        self._finish(uncertain=True)
        self._final_ranges.clear()
        self._latest_final_end_ms = None

    def _snapshot(self, *, final: bool) -> TranscriptCandidate:
        return TranscriptCandidate(
            turn_id=f"turn-{self._turn}",
            event_ids=tuple(self._turn_events),
            text=self._text,
            final=final,
            uncertain=self._uncertain,
            boundary_inferred=final,
            start_ms=self._start_ms,
            end_ms=self._end_ms,
            overlaps_turn_ids=self._overlaps_turn_ids,
        )

    def _finish(self, *, uncertain: bool) -> TranscriptCandidate | None:
        self._uncertain = self._uncertain or uncertain
        candidate = (
            TranscriptCandidate(
                turn_id=f"turn-{self._turn}",
                event_ids=tuple(self._turn_events),
                text=self._text,
                final=True,
                uncertain=self._uncertain,
                boundary_inferred=True,
                start_ms=self._start_ms,
                end_ms=self._end_ms,
                overlaps_turn_ids=self._overlaps_turn_ids,
            )
            if self._text.strip()
            else None
        )
        if (
            self._detect_late_overlap
            and candidate is not None
            and candidate.start_ms is not None
            and candidate.end_ms is not None
        ):
            self._final_ranges.append((candidate.turn_id, candidate.start_ms, candidate.end_ms))
            self._latest_final_end_ms = max(self._latest_final_end_ms or 0, candidate.end_ms)
        self._text = ""
        self._turn_events.clear()
        self._start_ms = None
        self._end_ms = None
        self._uncertain = False
        self._overlaps_turn_ids = ()
        return candidate
