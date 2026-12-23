from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from typing import Literal, Protocol, TypeVar

from .lookup import HistoryResult, LookupResult
from .policy import ExperimentPolicy, HazardDirective


class Lookup(Protocol):
    def get_open_work_order(self, wo_id: str) -> LookupResult: ...

    def get_caller_history(self, caller_phone: str) -> HistoryResult: ...


@dataclass(frozen=True)
class RoutineBlocked:
    directive: HazardDirective


@dataclass(frozen=True)
class LookupCancelled:
    outcome: Literal["cancelled"] = "cancelled"


class PendingLookup:
    """Single-use cancellation handle for a local synchronous lookup."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._started = False
        self._completed = False
        self._cancelled = False

    def cancel(self) -> bool:
        with self._lock:
            if not self._started or self._completed or self._cancelled:
                return False
            self._cancelled = True
            return True

    def _begin(self) -> None:
        with self._lock:
            if self._started:
                raise ValueError("lookup handle has already been used")
            self._started = True

    def _finish(self) -> bool:
        with self._lock:
            self._completed = True
            return self._cancelled


_Result = TypeVar("_Result", LookupResult, HistoryResult)
LookupOutcome = LookupResult | HistoryResult | RoutineBlocked | LookupCancelled


class AgentSession:
    """Local test transport scoped to a call by its harness, not a network API."""

    def __init__(self, policy: ExperimentPolicy, lookup: Lookup, call_id: str) -> None:
        self._policy = policy
        self._lookup = lookup
        self._call_id = call_id

    def report_hazard(self) -> HazardDirective:
        return self._policy.report_hazard(self._call_id)

    def _run_lookup(
        self,
        lookup: Callable[[], _Result],
        receive: Callable[[LookupOutcome], None],
        request: PendingLookup | None,
    ) -> None:
        if self._policy.is_escalated(self._call_id):
            receive(RoutineBlocked(HazardDirective.REQUEST_HUMAN_HANDOFF))
            return
        handle = request if request is not None else PendingLookup()
        handle._begin()
        try:
            result = lookup()
        finally:
            cancelled = handle._finish()
        outcome = LookupCancelled() if cancelled else result
        if not self._policy.publish_routine(self._call_id, receive, outcome):
            receive(RoutineBlocked(HazardDirective.REQUEST_HUMAN_HANDOFF))

    def publish_open_work_order(
        self,
        wo_id: str,
        receive: Callable[[LookupOutcome], None],
        *,
        request: PendingLookup | None = None,
    ) -> None:
        self._run_lookup(lambda: self._lookup.get_open_work_order(wo_id), receive, request)

    def publish_caller_history(
        self,
        caller_phone: str,
        receive: Callable[[LookupOutcome], None],
        *,
        request: PendingLookup | None = None,
    ) -> None:
        self._run_lookup(lambda: self._lookup.get_caller_history(caller_phone), receive, request)

    def invoke(
        self,
        name: str,
        arguments: dict[str, object],
        receive: Callable[[LookupOutcome], None] | None = None,
    ) -> HazardDirective | None:
        if name == "report_hazard" and not arguments:
            return self.report_hazard()
        if name == "get_open_work_order" and set(arguments) == {"wo_id"}:
            wo_id = arguments["wo_id"]
            if not isinstance(wo_id, str):
                raise ValueError("wo_id must be a string")
            if receive is None:
                raise ValueError("lookup requires a local result receiver")
            self.publish_open_work_order(wo_id, receive)
            return None
        if name == "get_caller_history" and set(arguments) == {"caller_phone"}:
            caller_phone = arguments["caller_phone"]
            if not isinstance(caller_phone, str):
                raise ValueError("caller_phone must be a string")
            if receive is None:
                raise ValueError("lookup requires a local result receiver")
            self.publish_caller_history(caller_phone, receive)
            return None
        raise ValueError(f"unsupported tool or invalid arguments: {name}")
