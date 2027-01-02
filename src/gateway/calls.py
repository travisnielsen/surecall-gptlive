from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import TypeGuard

from .call_control import CallControlState

_E164 = re.compile(r"^\+[1-9][0-9]{6,14}$")


def is_valid_caller_phone(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _E164.fullmatch(value) is not None


class Admission(Enum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    BUSY = "busy"


@dataclass(slots=True)
class Call:
    handle: str
    event_id: str
    context_hash: bytes
    started_at: float
    connection_id: str | None = None
    control: CallControlState | None = field(default=None, repr=False)
    media_attached: bool = False
    lookup_started: bool = False
    lookup_complete: asyncio.Event = field(default_factory=asyncio.Event)
    greeting_outcome: str | None = None
    greeting_name: str | None = None
    trusted_caller_phone: str | None = field(default=None, repr=False)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    media_ready: asyncio.Event = field(default_factory=asyncio.Event)
    media_closed: asyncio.Event = field(default_factory=asyncio.Event)
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    connected: asyncio.Event = field(default_factory=asyncio.Event)
    recording_active: asyncio.Event = field(default_factory=asyncio.Event)
    diagnostic_id: str = field(default_factory=lambda: secrets.token_hex(8))


class CallRegistry:
    def __init__(
        self,
        *,
        max_calls: int,
        max_history: int = 10000,
        history_seconds: float = 300,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_calls < 1 or max_history < max_calls or history_seconds <= 0:
            raise ValueError("invalid call registry limits")
        self._max_calls = max_calls
        self._max_history = max_history
        self._history_seconds = history_seconds
        self._clock = clock
        self._lock = asyncio.Lock()
        self._active: dict[str, Call] = {}
        self._event_history: dict[str, float] = {}
        self._context_history: dict[bytes, float] = {}

    async def admit(self, event_id: str, incoming_context: str) -> tuple[Admission, Call | None]:
        if (
            not event_id
            or len(event_id) > 512
            or not incoming_context
            or len(incoming_context) > 32768
        ):
            raise ValueError("invalid incoming call event")
        context_hash = hashlib.sha256(incoming_context.encode("utf-8")).digest()
        async with self._lock:
            now = self._clock()
            self._expire_history(now)
            if event_id in self._event_history or context_hash in self._context_history:
                return Admission.DUPLICATE, None
            if (
                len(self._active) >= self._max_calls
                or len(self._event_history) >= self._max_history
            ):
                return Admission.BUSY, None
            call = Call(secrets.token_urlsafe(24), event_id, context_hash, now)
            self._active[call.handle] = call
            self._event_history[event_id] = now
            self._context_history[context_hash] = now
            return Admission.ACCEPTED, call

    async def bind_answer(self, call: Call, connection_id: str) -> bool:
        if not connection_id or len(connection_id) > 512:
            return False
        async with self._lock:
            if self._active.get(call.handle) is not call or call.closed.is_set():
                return False
            if call.connection_id is not None:
                return call.connection_id == connection_id
            if any(other.connection_id == connection_id for other in self._active.values()):
                return False
            call.connection_id = connection_id
            call.control = CallControlState(call)
            call.ready.set()
            return True

    async def match(self, handle: str, connection_id: str, *, timeout: float = 10) -> Call | None:
        async with self._lock:
            call = self._active.get(handle)
        if call is None or not connection_id:
            return None
        try:
            await asyncio.wait_for(call.ready.wait(), timeout=timeout)
        except TimeoutError:
            return None
        async with self._lock:
            if (
                self._active.get(handle) is not call
                or call.closed.is_set()
                or call.connection_id != connection_id
            ):
                return None
            return call

    async def attach_media(self, call: Call) -> bool:
        async with self._lock:
            if (
                self._active.get(call.handle) is not call
                or call.closed.is_set()
                or call.media_attached
            ):
                return False
            call.media_attached = True
            call.media_ready.set()
            return True

    async def begin_lookup(self, call: Call) -> bool:
        async with self._lock:
            if (
                self._active.get(call.handle) is not call
                or call.closed.is_set()
                or call.lookup_started
            ):
                return False
            call.lookup_started = True
            return True

    async def complete_lookup(
        self,
        call: Call,
        outcome: str,
        greeting_name: str | None = None,
        *,
        trusted_caller_phone: str | None = None,
    ) -> bool:
        if outcome not in {"matched", "not_found", "ambiguous", "invalid", "unavailable"}:
            raise ValueError("invalid caller lookup outcome")
        if outcome == "matched":
            if (
                not isinstance(greeting_name, str)
                or not greeting_name
                or not greeting_name.strip()
                or greeting_name != greeting_name.strip()
                or len(greeting_name) > 80
                or any(ord(character) < 32 or ord(character) == 127 for character in greeting_name)
            ):
                raise ValueError("invalid caller greeting name")
        elif greeting_name is not None:
            raise ValueError("greeting name is only allowed for a matched caller")
        if trusted_caller_phone is not None and (
            outcome != "matched" or not is_valid_caller_phone(trusted_caller_phone)
        ):
            raise ValueError("trusted caller phone requires a matched caller and valid phone")
        async with self._lock:
            if (
                self._active.get(call.handle) is not call
                or call.closed.is_set()
                or not call.lookup_started
                or call.lookup_complete.is_set()
            ):
                return False
            call.greeting_outcome = outcome
            call.greeting_name = greeting_name
            call.trusted_caller_phone = trusted_caller_phone
            call.lookup_complete.set()
            return True

    async def active_calls(self) -> tuple[Call, ...]:
        async with self._lock:
            return tuple(self._active.values())

    async def close(self, call: Call) -> bool:
        async with self._lock:
            if self._active.get(call.handle) is not call:
                return False
            del self._active[call.handle]
            call.closed.set()
            call.lookup_started = False
            call.greeting_outcome = None
            call.greeting_name = None
            call.trusted_caller_phone = None
            call.ready.set()
            call.media_ready.set()
            call.lookup_complete.set()
            now = self._clock()
            self._event_history[call.event_id] = now
            self._context_history[call.context_hash] = now
            return True

    def _expire_history(self, now: float) -> None:
        threshold = now - self._history_seconds
        active_events = {call.event_id for call in self._active.values()}
        active_contexts = {call.context_hash for call in self._active.values()}
        self._event_history = {
            key: timestamp
            for key, timestamp in self._event_history.items()
            if timestamp > threshold or key in active_events
        }
        self._context_history = {
            key: timestamp
            for key, timestamp in self._context_history.items()
            if timestamp > threshold or key in active_contexts
        }
