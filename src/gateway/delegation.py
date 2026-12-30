from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from .messages import guidance
from .observation_state import ObservationDisposition
from .workflow import CallWorkflow, WorkflowPhase

logger = logging.getLogger("gateway")
SendEvent = Callable[[dict[str, Any]], Awaitable[None]]
GuardedSend = Callable[[dict[str, Any], Callable[[], bool]], Awaitable[bool]]


class WorkflowDelegation:
    """Notify the single runtime owner without blocking live media reception."""

    def __init__(
        self, workflow: CallWorkflow, send: GuardedSend, *,
        request: Callable[[str], None],
        input_pending: Callable[[], bool],
    ) -> None:
        self._workflow = workflow
        self._send = send
        self._ids: set[str] = set()
        self._request = request
        self._input_pending = input_pending

    async def created(self, event: dict[str, Any], send: SendEvent) -> None:
        delegation, offset = event.get("delegation"), event.get("offset_ms")
        if (
            not isinstance(delegation, dict)
            or delegation.get("target") != "client"
            or not isinstance(delegation.get("id"), str)
            or not delegation["id"].strip()
            or len(delegation["id"]) > 256
            or type(offset) is not int
            or offset < 0
        ):
            raise ValueError("Invalid client delegation")
        identifier = delegation["id"]
        if identifier in self._ids:
            return
        if len(self._ids) >= 128:
            raise RuntimeError("Client delegation limit exceeded")
        self._ids.add(identifier)
        self._request(identifier)
        for _ in range(3):
            snapshot = self._workflow.snapshot
            if snapshot.disposition is ObservationDisposition.CLOSED:
                return
            if self._input_pending():
                advice = guidance("delegation_input_pending")
            elif snapshot.phase in {WorkflowPhase.CALL_CLOSE, WorkflowPhase.FINISHING}:
                advice = guidance("delegation_closing")
            else:
                advice = guidance("delegation_collect")
            message = {
                "type": "session.thinking.append",
                "delegation_id": identifier,
                "content": guidance(
                    "delegation_context", guidance=advice, stage=snapshot.phase.value,
                ),
            }
            if await self._send(
                message, lambda snapshot=snapshot: self._workflow.snapshot == snapshot
            ):
                return
        logger.warning("Client delegation context was superseded by newer call state")

    async def close(self) -> None:
        self._ids.clear()
