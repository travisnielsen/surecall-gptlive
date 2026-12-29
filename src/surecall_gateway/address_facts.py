from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from .observation_state import ObservedTurn
from .semantic import AddressFact

AddressField = Literal["street_number", "street_name", "city"]
_FIELDS: tuple[AddressField, ...] = ("street_number", "street_name", "city")
_LIMITS: dict[AddressField, int] = {"street_number": 20, "street_name": 80, "city": 80}


@dataclass(frozen=True, slots=True)
class AddressCandidate:
    street_number: str = field(repr=False)
    street_name: str = field(repr=False)
    city: str = field(repr=False)
    source_turns: tuple[str, ...] = field(repr=False)
    unresolved: frozenset[AddressField]

    @property
    def ready(self) -> bool:
        return not self.unresolved and sum(bool(getattr(self, name)) for name in _FIELDS) >= 2


def _key(value: str) -> str:
    return " ".join(value.casefold().split())


def collect_address(turns: tuple[ObservedTurn, ...]) -> AddressCandidate:
    """Reconcile observed facts conservatively; the backend still verifies the address."""
    relevant = [turn for turn in turns if any(getattr(turn.observation, name) for name in _FIELDS)]
    values: dict[AddressField, dict[str, str]] = {name: {} for name in _FIELDS}
    denials: dict[AddressField, set[str]] = {name: set() for name in _FIELDS}
    uncertain: set[AddressField] = set()
    if any(
        turn.uncertain
        or type(turn.start_ms) is not int
        or type(turn.end_ms) is not int
        or turn.start_ms < 0
        or turn.end_ms < turn.start_ms
        for turn in relevant
    ):
        return AddressCandidate(
            "", "", "", tuple(turn.turn_id for turn in relevant), frozenset(_FIELDS)
        )
    native = all(turn.event_driven for turn in relevant)
    if not native:
        relevant.sort(key=lambda turn: turn.start_ms if turn.start_ms is not None else -1)
    if not native and any(
        previous.end_ms is None or current.start_ms is None or current.start_ms <= previous.end_ms
        for previous, current in zip(relevant, relevant[1:], strict=False)
    ):
        return AddressCandidate(
            "", "", "", tuple(turn.turn_id for turn in relevant), frozenset(_FIELDS)
        )

    for turn in relevant:
        for name in _FIELDS:
            facts: list[AddressFact] = getattr(turn.observation, name)
            if not facts:
                continue
            supplied: dict[str, str] = {}
            denied: set[str] = set()
            is_uncertain = False
            for fact in facts:
                if fact.state == "uncertain":
                    is_uncertain = True
                    continue
                if fact.value is None or not fact.value.strip() or len(fact.value) > _LIMITS[name]:
                    raise ValueError(f"invalid observed {name}")
                value = fact.value.strip()
                key = _key(value)
                if fact.state == "provided":
                    supplied[key] = value
                else:
                    denied.add(key)
            for key in denied:
                values[name].pop(key, None)
            denials[name].update(denied)
            values[name].update(supplied)
            if is_uncertain or supplied.keys() & denials[name] or (denied and not supplied):
                uncertain.add(name)
            elif supplied:
                uncertain.discard(name)

    unresolved: frozenset[AddressField] = frozenset(
        name for name in _FIELDS if name in uncertain or len(values[name]) > 1
    )
    return AddressCandidate(
        *(next(iter(values[name].values())) if len(values[name]) == 1 else "" for name in _FIELDS),
        source_turns=tuple(turn.turn_id for turn in relevant),
        unresolved=unresolved,
    )
