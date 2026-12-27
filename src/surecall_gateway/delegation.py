from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from .mcp_client import ConnectivityOutcome
from .observation_state import ObservationDisposition
from .workflow import CallWorkflow

logger = logging.getLogger("surecall.gateway")
SendEvent = Callable[[dict[str, Any]], Awaitable[None]]
GuardedSend = Callable[[dict[str, Any], Callable[[], bool]], Awaitable[bool]]
_CONNECTIVITY_PHRASES = {
    "check backend connection",
    "check the backend connection",
    "please check backend connection",
    "please check the backend connection",
}
_MESSAGES = {
    ConnectivityOutcome.CONFIRMED: "The SureCall backend connection is working.",
    ConnectivityOutcome.DENIED: "The backend connection check was not authorized.",
    ConnectivityOutcome.FAILED: "The backend connection check failed.",
    ConnectivityOutcome.UNAVAILABLE: "I could not verify the backend connection.",
}


class ConnectivityClient(Protocol):
    async def check(self) -> ConnectivityOutcome: ...


class WorkflowDelegation:
    """Correlate client delegations with the independently managed call flow."""

    def __init__(self, workflow: CallWorkflow, send: GuardedSend) -> None:
        self._workflow = workflow
        self._send = send
        self._ids: set[str] = set()

    def transcript(self, event: dict[str, Any]) -> None:
        pass

    def finished(self, event: dict[str, Any]) -> None:
        pass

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
        for _ in range(3):
            snapshot = self._workflow.snapshot
            if snapshot.disposition is ObservationDisposition.CLOSED:
                return
            message = {
                "type": "session.thinking.append",
                "delegation_id": identifier,
                "content": (
                    "The application manages this call and will provide current instructions "
                    "and verified results. Its current phase is "
                    f"{snapshot.phase.value}; the best-effort consecutive off-topic count is "
                    f"{snapshot.off_topic_streak}. Follow the latest application instructions; "
                    "do not invent results or claim that an action succeeded."
                ),
            }
            if await self._send(
                message, lambda snapshot=snapshot: self._workflow.snapshot == snapshot
            ):
                return
        logger.warning("Client delegation context was superseded by newer call state")

    async def close(self) -> None:
        self._ids.clear()


class ConnectivityDelegation:
    def __init__(
        self,
        client: ConnectivityClient,
        *,
        settle_seconds: float = 0.4,
        transcript_timeout: float = 1.5,
    ) -> None:
        if settle_seconds <= 0 or transcript_timeout < settle_seconds:
            raise ValueError("Invalid transcript timing limits")
        self._client = client
        self._settle_seconds = settle_seconds
        self._transcript_timeout = transcript_timeout
        self._text = ""
        self._start_ms: int | None = None
        self._end_ms: int | None = None
        self._updated_at = 0.0
        self._sequence = 0
        self._consumed_sequence = 0
        self._ids: set[str] = set()
        self._pending: asyncio.Task[None] | None = None
        self._pending_id: str | None = None

    def transcript(self, event: dict[str, Any]) -> None:
        text, start, end = event.get("delta"), event.get("start_ms"), event.get("end_ms")
        if (
            not isinstance(text, str)
            or type(start) is not int
            or type(end) is not int
            or start < 0
            or end < start
            or len(text) > 1024
            or (self._end_ms is not None and start < self._end_ms)
        ):
            self._text = ""
            self._start_ms = None
            self._end_ms = None
            self._sequence += 1
            return
        if self._end_ms is None or start - self._end_ms > 1500:
            self._text = ""
            self._start_ms = start
        self._text += text
        self._end_ms = end
        self._updated_at = time.monotonic()
        self._sequence += 1
        if len(self._text) > 1024:
            self._text = ""

    async def created(self, event: dict[str, Any], send: SendEvent) -> None:
        delegation = event.get("delegation")
        offset = event.get("offset_ms")
        if (
            not isinstance(delegation, dict)
            or delegation.get("target") != "client"
            or not isinstance(delegation.get("id"), str)
            or not delegation["id"]
            or len(delegation["id"]) > 256
            or type(offset) is not int
            or offset < 0
        ):
            raise ValueError("Invalid client delegation")
        delegation_id = delegation["id"]
        if delegation_id in self._ids:
            return
        logger.info("Client delegation received")
        if len(self._ids) >= 128:
            await self._send(send, delegation_id, ConnectivityOutcome.UNAVAILABLE)
            return
        self._ids.add(delegation_id)
        if self._pending is not None and not self._pending.done():
            await self._send(send, delegation_id, ConnectivityOutcome.UNAVAILABLE)
            return
        self._pending_id = delegation_id
        self._pending = asyncio.create_task(self._resolve(delegation_id, offset, send))
        self._pending.add_done_callback(self._report_failure)

    def finished(self, event: dict[str, Any]) -> None:
        status = event.get("status")
        if (
            event.get("delegation_id") == self._pending_id
            and isinstance(status, str)
            and status in {"cancelled", "failed"}
            and self._pending is not None
            and not self._pending.done()
        ):
            self._pending.cancel()

    @staticmethod
    def _report_failure(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.error("Client delegation failed")

    async def _resolve(self, delegation_id: str, offset_ms: int, send: SendEvent) -> None:
        deadline = time.monotonic() + self._transcript_timeout
        while time.monotonic() < deadline:
            candidate = (
                self._sequence > self._consumed_sequence
                and self._start_ms is not None
                and self._end_ms is not None
                and self._start_ms >= offset_ms - 8000
                and self._end_ms <= offset_ms + 500
            )
            if candidate and time.monotonic() - self._updated_at >= self._settle_seconds:
                break
            await asyncio.sleep(min(0.05, max(0, deadline - time.monotonic())))
        sequence = self._sequence
        normalized = re.sub(r"[^a-z0-9\s]", "", self._text.lower())
        normalized = " ".join(normalized.split())
        fresh = (
            sequence > self._consumed_sequence
            and self._updated_at > 0
            and time.monotonic() - self._updated_at <= 8
            and self._start_ms is not None
            and self._end_ms is not None
            and self._start_ms >= offset_ms - 8000
            and self._end_ms <= offset_ms + 500
        )
        self._consumed_sequence = sequence
        if not fresh:
            logger.warning("Client delegation not dispatched: reason=missing_or_stale_transcript")
            await self._send(send, delegation_id, ConnectivityOutcome.UNAVAILABLE)
            return
        if normalized not in _CONNECTIVITY_PHRASES:
            logger.warning("Client delegation not dispatched: reason=unsupported_request")
            await self._send(send, delegation_id, ConnectivityOutcome.UNAVAILABLE)
            return
        logger.info("Client delegation dispatched: action=check_connectivity")
        outcome = await self._client.check()
        if self._sequence != sequence:
            logger.warning("Client delegation result superseded by newer caller input")
            outcome = ConnectivityOutcome.UNAVAILABLE
        await self._send(send, delegation_id, outcome)

    @staticmethod
    async def _send(send: SendEvent, delegation_id: str, outcome: ConnectivityOutcome) -> None:
        await send(
            {
                "type": "session.commentary.append",
                "delegation_id": delegation_id,
                "content": _MESSAGES[outcome],
            }
        )
        logger.info("Client delegation result sent: outcome=%s", outcome.value)

    async def close(self) -> None:
        if self._pending is not None:
            if not self._pending.done():
                self._pending.cancel()
            await asyncio.gather(self._pending, return_exceptions=True)
