from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class LookupStatus(StrEnum):
    FOUND = "found"
    NOT_FOUND = "not_found"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class WorkOrder:
    wo_id: str
    status: str
    description: str
    created_at: str | None = None
    updated_at: str | None = None
    notes: str = ""


@dataclass(frozen=True)
class Caller:
    caller_phone: str
    unit: str
    work_order_ids: tuple[str, ...]


@dataclass(frozen=True)
class LookupResult:
    outcome: LookupStatus
    order: WorkOrder | None = None


@dataclass(frozen=True)
class HistoryResult:
    outcome: LookupStatus
    callers: tuple[Caller, ...] = ()


def normalize_caller_phone(value: str) -> str:
    phone_part = value.rsplit("+", maxsplit=1)[-1]
    return "".join(character for character in phone_part if character.isdigit())


class InMemoryLookup:
    """Read-only in-memory analogue of the peer API's open-order lookup."""

    def __init__(self, orders: Mapping[str, WorkOrder], callers: tuple[Caller, ...] = ()) -> None:
        self._orders = dict(orders)
        if any(key != order.wo_id for key, order in self._orders.items()):
            raise ValueError("order keys must match work-order IDs")
        if any(not caller.caller_phone or not caller.caller_phone.isdigit() for caller in callers):
            raise ValueError("caller phone keys must contain only digits")
        self._callers = callers

    def get_open_work_order(self, wo_id: str) -> LookupResult:
        if not wo_id.strip():
            raise ValueError("work-order ID must not be blank")
        order = self._orders.get(wo_id)
        if order is None or order.status.upper() in {"CERRADO", "ANULADO"}:
            return LookupResult(LookupStatus.NOT_FOUND)
        return LookupResult(LookupStatus.FOUND, order)

    def get_caller_history(self, caller_phone: str) -> HistoryResult:
        normalized = normalize_caller_phone(caller_phone)
        if not normalized:
            raise ValueError("caller phone must contain digits")
        callers = tuple(
            Caller(
                caller_phone=caller.caller_phone,
                unit=caller.unit,
                work_order_ids=tuple(
                    wo_id
                    for wo_id in caller.work_order_ids
                    if self.get_open_work_order(wo_id).outcome is LookupStatus.FOUND
                ),
            )
            for caller in self._callers
            if caller.caller_phone == normalized
        )
        return HistoryResult(LookupStatus.FOUND if callers else LookupStatus.NOT_FOUND, callers)


class UnavailableLookup:
    def get_open_work_order(self, wo_id: str) -> LookupResult:
        if not wo_id.strip():
            raise ValueError("work-order ID must not be blank")
        return LookupResult(LookupStatus.UNAVAILABLE)

    def get_caller_history(self, caller_phone: str) -> HistoryResult:
        if not normalize_caller_phone(caller_phone):
            raise ValueError("caller phone must contain digits")
        return HistoryResult(LookupStatus.UNAVAILABLE)
