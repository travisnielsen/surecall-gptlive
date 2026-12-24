from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from threading import RLock
from typing import TypeVar

_Result = TypeVar("_Result")


class SafetyState(StrEnum):
    UNKNOWN = "unknown"
    SAFE = "safe"
    HAZARD = "hazard"


class EvidenceStatus(StrEnum):
    UNKNOWN = "unknown"
    HEARD_AND_ANSWERED = "heard_and_answered"
    CONTRADICTORY = "contradictory"


class CreateReason(StrEnum):
    ESCALATION = "escalation"
    MISSING_ISSUE = "missing_issue"
    STALE_ISSUE = "stale_issue"
    STALE_SAFETY = "stale_safety"
    MISSING_EVIDENCE = "missing_evidence"
    UNSAFE = "unsafe"
    CREATION_DISABLED = "creation_disabled"


class HazardDirective(StrEnum):
    REQUEST_HUMAN_HANDOFF = "request_human_handoff"


@dataclass(frozen=True)
class Issue:
    summary: str
    revision: int
    safety_revision: int
    safety: SafetyState = SafetyState.UNKNOWN
    evidence: EvidenceStatus = EvidenceStatus.UNKNOWN


@dataclass
class _Call:
    escalation_latched: bool = False
    issues: dict[str, Issue] = field(default_factory=dict)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: CreateReason


class ExperimentPolicy:
    """In-memory test policy; its trusted inputs do not establish real call identity."""

    def __init__(self) -> None:
        self._calls: dict[str, _Call] = {}
        self._lock = RLock()

    def start_call(self, call_id: str) -> None:
        if not call_id.strip():
            raise ValueError("call_id must not be blank")
        with self._lock:
            if call_id in self._calls:
                raise ValueError("call already exists")
            self._calls[call_id] = _Call()

    def update_issue(self, call_id: str, issue_id: str, summary: str) -> Issue:
        if not issue_id.strip() or not summary.strip():
            raise ValueError("issue_id and summary must not be blank")
        with self._lock:
            call = self._calls[call_id]
            old = call.issues.get(issue_id)
            issue = Issue(
                summary=summary.strip(),
                revision=old.revision + 1 if old else 1,
                safety_revision=old.safety_revision + 1 if old else 1,
            )
            call.issues[issue_id] = issue
            return issue

    def record_safety(
        self,
        call_id: str,
        issue_id: str,
        *,
        issue_revision: int,
        safety: SafetyState,
        evidence: EvidenceStatus,
    ) -> Issue:
        if not isinstance(safety, SafetyState) or not isinstance(evidence, EvidenceStatus):
            raise ValueError("invalid safety or evidence value")
        with self._lock:
            call = self._calls[call_id]
            previous = call.issues[issue_id]
            if issue_revision != previous.revision:
                raise ValueError("stale issue revision")
            issue = Issue(
                summary=previous.summary,
                revision=previous.revision,
                safety_revision=previous.safety_revision + 1,
                safety=safety,
                evidence=evidence,
            )
            call.issues[issue_id] = issue
            if safety is SafetyState.HAZARD:
                call.escalation_latched = True
            return issue

    def report_hazard(self, call_id: str) -> HazardDirective:
        with self._lock:
            self._calls[call_id].escalation_latched = True
            return HazardDirective.REQUEST_HUMAN_HANDOFF

    def is_escalated(self, call_id: str) -> bool:
        with self._lock:
            return self._calls[call_id].escalation_latched

    def publish_routine(
        self, call_id: str, receive: Callable[[_Result], None], result: _Result
    ) -> bool:
        """Hand off locally under the hazard lock; the receiver must not block."""
        with self._lock:
            if self._calls[call_id].escalation_latched:
                return False
            receive(result)
            return True

    def evaluate_create(
        self, call_id: str, issue_id: str, *, issue_revision: int, safety_revision: int
    ) -> Decision:
        with self._lock:
            call = self._calls[call_id]
            issue = call.issues.get(issue_id)
            if call.escalation_latched:
                reason = CreateReason.ESCALATION
            elif issue is None:
                reason = CreateReason.MISSING_ISSUE
            elif issue.revision != issue_revision:
                reason = CreateReason.STALE_ISSUE
            elif issue.safety_revision != safety_revision:
                reason = CreateReason.STALE_SAFETY
            elif issue.evidence is not EvidenceStatus.HEARD_AND_ANSWERED:
                reason = CreateReason.MISSING_EVIDENCE
            elif issue.safety is not SafetyState.SAFE:
                reason = CreateReason.UNSAFE
            else:
                reason = CreateReason.CREATION_DISABLED
            return Decision(allowed=False, reason=reason)
