from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .transcript import TranscriptAssembler, TranscriptCandidate

SAFETY_QUESTION = "Before we continue, is anyone trapped, hurt, or otherwise in immediate danger?"
TRANSFER_ANNOUNCEMENT = "I am going to transfer you to a live agent."
ISSUE_CLARIFICATION = "Please describe the complete issue again, including all relevant details."
TEXT_UPDATES_QUESTION = "Would you like to receive text updates about this work order?"
CLOSE_QUESTION = "Is there anything else I can help you with?"
HANDOFF_QUESTION = (
    "I couldn't verify your information. Would you like me to transfer you to a live agent?"
)
NORMAL_GOODBYE = "Thank you for calling. Goodbye."
OFF_TOPIC_GOODBYE = "I can only help with elevator and escalator service. Goodbye."
TRANSFER_FAILURE = (
    "I could not transfer your call. If anyone is in danger, "
    "please contact emergency services or building personnel immediately. Goodbye."
)


def issue_review_prompt(description: str) -> str:
    if not isinstance(description, str) or not description.strip() or len(description) > 512:
        raise ValueError("invalid issue description")
    return (
        f"I have recorded the issue as: {description.strip()}. Would you like to change anything?"
    )


@dataclass(frozen=True, slots=True)
class QuestionEvidence:
    call_id: str
    issue_revision: int
    end_ms: int
    event_ids: tuple[str, ...]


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
                and candidate.text.lstrip().startswith(self._text)
            ):
                self._emitted = True
                return candidate
        return None

    def clear(self) -> None:
        self._assembler.clear()
        self._after_ms = None
        self._emitted = False


class SafetyQuestionEvidence:
    """Track generated output text; it does not prove playback or caller hearing."""

    def __init__(self, call_id: str) -> None:
        if not isinstance(call_id, str) or not call_id.strip() or len(call_id) > 128:
            raise ValueError("invalid call ID")
        self._call_id = call_id
        self._speech = _GeneratedSpeech(SAFETY_QUESTION)
        self._issue_revision: int | None = None

    def arm(self, issue_revision: int, *, after_ms: int) -> None:
        if type(issue_revision) is not int or issue_revision < 1:
            raise ValueError("invalid issue revision")
        self._speech.arm(after_ms)
        self._issue_revision = issue_revision

    def feed(self, event: dict[str, Any]) -> QuestionEvidence | None:
        if self._issue_revision is None:
            raise ValueError("safety question evidence is not armed")
        candidate = self._speech.feed(event)
        if candidate is None or candidate.end_ms is None:
            return None
        return QuestionEvidence(
            self._call_id, self._issue_revision, candidate.end_ms, candidate.event_ids
        )

    def clear(self) -> None:
        self._speech.clear()
        self._issue_revision = None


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


class IssueClarificationEvidence:
    """Track a generated clarification request, not playback or hearing."""

    def __init__(self) -> None:
        self._speech = _GeneratedSpeech(ISSUE_CLARIFICATION)

    def arm(self, *, after_ms: int) -> None:
        self._speech.arm(after_ms)

    def feed(self, event: dict[str, Any]) -> int | None:
        candidate = self._speech.feed(event)
        return candidate.end_ms if candidate is not None else None

    def clear(self) -> None:
        self._speech.clear()


class IntakePromptEvidence:
    """Track a specific generated intake prompt, not audio playback."""

    def __init__(self, call_id: str, issue_revision: int, prompt: str) -> None:
        if (
            not isinstance(call_id, str)
            or not call_id.strip()
            or len(call_id) > 128
            or type(issue_revision) is not int
            or issue_revision < 1
            or not isinstance(prompt, str)
            or not prompt.strip()
            or len(prompt) > 1024
        ):
            raise ValueError("invalid intake prompt")
        self._call_id = call_id
        self._issue_revision = issue_revision
        self._speech = _GeneratedSpeech(prompt)

    def arm(self, *, after_ms: int) -> None:
        self._speech.arm(after_ms)

    def feed(self, event: dict[str, Any]) -> QuestionEvidence | None:
        candidate = self._speech.feed(event)
        if candidate is None or candidate.end_ms is None:
            return None
        return QuestionEvidence(
            self._call_id, self._issue_revision, candidate.end_ms, candidate.event_ids
        )

    def clear(self) -> None:
        self._speech.clear()


class ClosingQuestionEvidence:
    """Track a generated closing question, not playback or hearing."""

    def __init__(self) -> None:
        self._speech = _GeneratedSpeech(CLOSE_QUESTION)

    def arm(self, *, after_ms: int) -> None:
        self._speech.arm(after_ms)

    def feed(self, event: dict[str, Any]) -> int | None:
        candidate = self._speech.feed(event)
        return candidate.end_ms if candidate is not None else None

    def clear(self) -> None:
        self._speech.clear()


class HandoffQuestionEvidence:
    """Track a generated handoff question, not playback or hearing."""

    def __init__(self) -> None:
        self._speech = _GeneratedSpeech(HANDOFF_QUESTION)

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


def answer_follows_question(
    question: QuestionEvidence, answer: TranscriptCandidate, issue_revision: int
) -> bool:
    return (
        type(issue_revision) is int
        and issue_revision == question.issue_revision
        and answer.final
        and not answer.uncertain
        and answer.start_ms is not None
        and answer.start_ms > question.end_ms
    )
