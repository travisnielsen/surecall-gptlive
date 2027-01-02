from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from .messages import spoken
from .transcript import TranscriptAssembler, TranscriptCandidate

SAFETY_QUESTION = spoken("safety_question")
SAFETY_RECHECK_QUESTION = spoken("safety_recheck_question")
TRANSFER_ANNOUNCEMENT = spoken("transfer_announcement")
ISSUE_CLARIFICATION = spoken("issue_clarification")
CLOSE_QUESTION = spoken("close_question")
HANDOFF_QUESTION = spoken("handoff_question")
NORMAL_GOODBYE = spoken("normal_goodbye")
OFF_TOPIC_GOODBYE = spoken("off_topic_goodbye")
TRANSFER_FAILURE = spoken("transfer_failure")


def issue_review_prompt(description: str, *, revised: bool = False) -> str:
    if not isinstance(description, str) or not description.strip() or len(description) > 512:
        raise ValueError("invalid issue description")
    # A revised description is not re-opened for changes; the next question is asked instead.
    key = "issue_update_review" if revised else "issue_review"
    return spoken(key, description=description.strip())


@dataclass(frozen=True, slots=True)
class QuestionEvidence:
    call_id: str
    issue_revision: int
    end_ms: int
    event_ids: tuple[str, ...]


def _goodbye_matches(prompt: str, text: str) -> bool:
    def words(value: str) -> list[str]:
        return "".join(
            character if character.isalnum() else " " for character in value.casefold()
        ).split()

    expected, observed = words(prompt), words(text)
    # A high-scoring unfinished prefix must not authorize hangup before the final word.
    return bool(observed) and observed[-1] == expected[-1] and (
        SequenceMatcher(None, expected, observed, autojunk=False).ratio() >= 0.8
    )


class _GeneratedSpeech:
    def __init__(self, text: str) -> None:
        self._text = text
        self._assembler = TranscriptAssembler()
        self._after_ms: int | None = None
        self._emitted = False

    def arm(self, after_ms: int) -> None:
        if type(after_ms) is not int or after_ms < 0:
            raise ValueError("invalid directive timeline")
        self._assembler.clear()
        self._after_ms = after_ms
        self._emitted = False

    def feed(self, event: dict[str, Any]) -> TranscriptCandidate | None:
        if self._after_ms is None:
            raise ValueError("speech evidence is not armed")
        if event.get("type") != "session.output_transcript.delta":
            raise ValueError("expected an assistant output transcript event")
        if self._emitted:
            return None
        for candidate in self._assembler.feed(event):
            if (
                not candidate.uncertain
                and candidate.start_ms is not None
                and candidate.start_ms >= self._after_ms
                and candidate.end_ms is not None
                and (
                    candidate.text.lstrip().startswith(self._text)
                    # The voice may lead in: "Thanks, I'll check that. I am going to..."
                    or any(f"{mark} {self._text}" in candidate.text for mark in ".?!")
                    or f", {self._text[0].lower()}{self._text[1:]}" in candidate.text
                    or (
                        self._text in {NORMAL_GOODBYE, OFF_TOPIC_GOODBYE}
                        and _goodbye_matches(self._text, candidate.text)
                    )
                )
            ):
                self._emitted = True
                return candidate
        return None

    def clear(self) -> None:
        self._assembler.clear()
        self._after_ms = None
        self._emitted = False


class TransferAnnouncementEvidence:
    """Track the requested transfer announcement in generated text, not audio playback."""

    def __init__(self) -> None:
        self._speech = _GeneratedSpeech(TRANSFER_ANNOUNCEMENT)

    def arm(self, *, after_ms: int) -> None:
        self._speech.arm(after_ms)

    def feed(self, event: dict[str, Any]) -> int | None:
        candidate = self._speech.feed(event)
        return candidate.end_ms if candidate is not None else None

    def clear(self) -> None:
        self._speech.clear()


class TerminalPromptEvidence:
    """Track a generated terminal prompt, not playback or hearing."""

    def __init__(self, prompt: str) -> None:
        if prompt not in {NORMAL_GOODBYE, OFF_TOPIC_GOODBYE, TRANSFER_FAILURE}:
            raise ValueError("invalid terminal prompt")
        self._speech = _GeneratedSpeech(prompt)

    def arm(self, *, after_ms: int) -> None:
        self._speech.arm(after_ms)

    def feed(self, event: dict[str, Any]) -> int | None:
        candidate = self._speech.feed(event)
        return candidate.end_ms if candidate is not None else None

    def clear(self) -> None:
        self._speech.clear()
