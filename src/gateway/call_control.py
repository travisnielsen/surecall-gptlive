from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from .calls import Call

logger = logging.getLogger(__name__)


class ControlState(StrEnum):
    READY = "ready"
    ANNOUNCING = "announcing"
    TRANSFERRING = "transferring"
    TRANSFER_ACCEPTED = "transfer_accepted"
    TRANSFER_FAILED = "transfer_failed"
    TRANSFER_UNKNOWN = "transfer_unknown"
    HANGUP_IN_FLIGHT = "hangup_in_flight"
    HANGUP_SUBMITTED = "hangup_submitted"
    HANGUP_UNKNOWN = "hangup_unknown"


class CallControlState:
    """Track provider actions; callbacks and announcement evidence are supplied by the caller."""

    def __init__(self, call: Call) -> None:
        if not call.connection_id or call.closed.is_set():
            raise ValueError("call control requires an active provider connection")
        self._call = call
        self._connection_id = call.connection_id
        self._state = ControlState.READY
        self._operation_context: str | None = None
        self._transfer_event = asyncio.Event()
        self._lock = asyncio.Lock()

    @property
    def state(self) -> ControlState:
        return self._state

    def _set_state(self, state: ControlState) -> None:
        previous = self._state
        self._state = state
        logger.debug(
            "Call control state: call=%s previous=%s state=%s operation=%s",
            self._call.diagnostic_id, previous, state, self._operation_context,
        )

    async def transfer(
        self,
        announce: Callable[[], Awaitable[None]],
        submit: Callable[[str, str], Awaitable[None]],
        *,
        timeout: float,
    ) -> ControlState:
        if timeout <= 0:
            raise ValueError("transfer timeout must be positive")
        async with self._lock:
            if self._state is not ControlState.READY or self._call.closed.is_set():
                raise ValueError("call is not available for transfer")
            self._operation_context = str(uuid4())
            self._set_state(ControlState.ANNOUNCING)
            operation = self._operation_context
        announced = False
        try:
            await asyncio.wait_for(announce(), timeout)
            announced = True
        finally:
            if not announced:
                async with self._lock:
                    self._set_state(ControlState.TRANSFER_FAILED)
        async with self._lock:
            if self._call.closed.is_set():
                self._set_state(ControlState.TRANSFER_FAILED)
                raise ValueError("call closed before transfer submission")
            self._set_state(ControlState.TRANSFERRING)
        submitted = False
        deadline = asyncio.get_running_loop().time() + timeout
        try:
            await asyncio.wait_for(submit(self._connection_id, operation), timeout)
            submitted = True
        finally:
            if not submitted:
                async with self._lock:
                    if self._state is ControlState.TRANSFERRING:
                        self._set_state(ControlState.TRANSFER_UNKNOWN)
        try:
            await asyncio.wait_for(
                self._transfer_event.wait(),
                max(0.0, deadline - asyncio.get_running_loop().time()),
            )
        except TimeoutError:
            pass
        finally:
            async with self._lock:
                if self._state is ControlState.TRANSFERRING:
                    self._set_state(ControlState.TRANSFER_UNKNOWN)
        return self._state

    async def transfer_event(
        self, connection_id: str, operation_context: str, *, accepted: bool
    ) -> bool:
        if type(accepted) is not bool:
            raise ValueError("invalid transfer event outcome")
        async with self._lock:
            if (
                connection_id != self._connection_id
                or operation_context != self._operation_context
                or self._state
                not in {
                    ControlState.TRANSFERRING,
                    ControlState.TRANSFER_UNKNOWN,
                }
            ):
                logger.debug(
                    "Transfer callback ignored: call=%s state=%s connection_matches=%s "
                    "operation_matches=%s",
                    self._call.diagnostic_id, self._state, connection_id == self._connection_id,
                    operation_context == self._operation_context,
                )
                return False
            self._set_state(
                ControlState.TRANSFER_ACCEPTED if accepted else ControlState.TRANSFER_FAILED
            )
            self._transfer_event.set()
            return True

    async def hang_up(
        self,
        submit: Callable[[str], Awaitable[None]],
        *,
        timeout: float,
        allowed: Callable[[], bool] | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("hangup timeout must be positive")
        async with self._lock:
            if self._state not in {ControlState.READY, ControlState.TRANSFER_FAILED}:
                raise ValueError("call cannot safely be hung up in its current state")
            if self._call.closed.is_set():
                raise ValueError("call is closed")
            if allowed is not None and not allowed():
                raise ValueError("call hangup is no longer authorized")
            self._set_state(ControlState.HANGUP_IN_FLIGHT)
        submitted = False
        try:
            await asyncio.wait_for(submit(self._connection_id), timeout)
            submitted = True
        finally:
            async with self._lock:
                self._set_state(
                    ControlState.HANGUP_SUBMITTED if submitted else ControlState.HANGUP_UNKNOWN
                )
