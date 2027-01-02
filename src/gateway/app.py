from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import urlsplit

from azure.core.exceptions import AzureError
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import JSONResponse

from .call_control import ControlState
from .calls import Admission, Call, CallRegistry, is_valid_caller_phone
from .recording import (
    RECORDING_FILE_EVENT,
    RECORDING_STATE_EVENT,
    log_recording_files,
    record_state,
)
from .telemetry import GatewayTelemetry

logger = logging.getLogger("gateway")
_MAX_BODY = 65536


class Authorizer(Protocol):
    def authorize(self, header: str) -> int: ...


class CallControl(Protocol):
    async def answer(self, incoming_context: str, callback_url: str, media_url: str) -> str: ...
    async def hang_up(self, connection_id: str) -> None: ...


class MediaRelay(Protocol):
    async def __call__(self, websocket: WebSocket, call: Call) -> None: ...


class CallerLookup(Protocol):
    async def lookup_caller_greeting(self, caller_phone: str) -> object: ...


@dataclass(frozen=True, slots=True)
class GatewaySettings:
    public_url: str
    acs_resource_id: str
    target_raw_id: str
    max_calls: int = 1
    answer_timeout: float = 15
    media_timeout: float = 20
    call_timeout: float = 900
    log_caller_id: bool = False

    def __post_init__(self) -> None:
        url = urlsplit(self.public_url)
        if (
            url.scheme != "https"
            or not url.netloc
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path.rstrip("/")
        ):
            raise ValueError("gateway public URL must be an HTTPS origin")
        if not self.acs_resource_id.strip() or not self.target_raw_id.strip():
            raise ValueError("ACS resource ID and incoming target are required")
        if min(self.max_calls, self.answer_timeout, self.media_timeout, self.call_timeout) <= 0:
            raise ValueError("gateway limits must be positive")


async def _read_events(request: Request) -> list[dict[str, Any]]:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > _MAX_BODY:
            raise HTTPException(413, "Event payload is too large")
    try:
        events = json.loads(body)
    except (ValueError, UnicodeDecodeError) as error:
        raise HTTPException(400, "Invalid event payload") from error
    if not isinstance(events, list) or not events or len(events) > 20:
        raise HTTPException(400, "Expected a non-empty event array")
    if not all(isinstance(event, dict) for event in events):
        raise HTTPException(400, "Invalid event")
    return events


async def _authorize(authorizer: Authorizer, header: str) -> None:
    status = await asyncio.to_thread(authorizer.authorize, header)
    if status != 200:
        raise HTTPException(status, "Provider authorization failed")


def _is_recent(value: object, *, now: datetime) -> bool:
    if not isinstance(value, str):
        return False
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return timestamp.tzinfo is not None and now - timedelta(
        seconds=90
    ) <= timestamp <= now + timedelta(seconds=30)


def _acs_caller_phone(data: dict[str, Any]) -> str | None:
    caller = data.get("from")
    if not isinstance(caller, dict) or caller.get("kind") != "phoneNumber":
        return None
    phone = caller.get("phoneNumber")
    value = phone.get("value") if isinstance(phone, dict) else None
    if not is_valid_caller_phone(value):
        return None
    if "rawId" in caller:
        raw_id = caller["rawId"]
        raw_phone = raw_id.removeprefix("4:") if isinstance(raw_id, str) else None
        if raw_phone != value:
            return None
    return value


def create_app(
    settings: GatewaySettings,
    eventgrid_auth: Authorizer,
    acs_auth: Authorizer,
    acs: CallControl,
    relay: MediaRelay,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    startup: Callable[[], Awaitable[None]] | None = None,
    shutdown: Callable[[], Awaitable[None]] | None = None,
    caller_lookup: CallerLookup | None = None,
    telemetry: GatewayTelemetry | None = None,
) -> FastAPI:
    registry = CallRegistry(max_calls=settings.max_calls)
    guards: set[asyncio.Task[None]] = set()

    async def finish(call: Call, *, hang_up: bool) -> None:
        if not hang_up or not call.connection_id:
            await registry.close(call)
            return
        control = call.control
        if control is None:
            logger.error("Call control unavailable; refusing untracked hangup")
            return
        try:
            await control.hang_up(acs.hang_up, timeout=10)
        except ValueError as error:
            reason = (
                "call_closed" if call.closed.is_set()
                else "provider_value_error" if control.state in {
                    ControlState.HANGUP_SUBMITTED, ControlState.HANGUP_UNKNOWN,
                }
                else "control_state"
            )
            logger.debug(
                "Call cleanup hangup rejected: call=%s state=%s closed=%s error_type=%s reason=%s",
                call.diagnostic_id, control.state, call.closed.is_set(), type(error).__name__,
                reason,
            )
            if control.state is ControlState.TRANSFER_ACCEPTED:
                await registry.close(call)
            elif control.state in {ControlState.HANGUP_SUBMITTED, ControlState.HANGUP_UNKNOWN}:
                await registry.close(call)
            elif control.state is not ControlState.HANGUP_IN_FLIGHT:
                logger.warning(
                    "Call cleanup hangup deferred: call=%s state=%s closed=%s error_type=%s "
                    "reason=%s",
                    call.diagnostic_id, control.state, call.closed.is_set(), type(error).__name__,
                    reason,
                )
            return
        except (AzureError, TimeoutError) as error:
            logger.error(
                "Call hangup failed: call=%s state=%s closed=%s error_type=%s",
                call.diagnostic_id, control.state, call.closed.is_set(), type(error).__name__,
            )
        finally:
            if control.state in {ControlState.HANGUP_SUBMITTED, ControlState.HANGUP_UNKNOWN}:
                await registry.close(call)

    async def guard(call: Call) -> None:
        try:
            await asyncio.wait_for(call.media_ready.wait(), timeout=settings.media_timeout)
            if not call.closed.is_set():
                await asyncio.wait_for(call.closed.wait(), timeout=settings.call_timeout)
        except TimeoutError:
            logger.warning("Call timed out")
            await finish(call, hang_up=True)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            if startup is not None:
                await startup()
            yield
        finally:
            try:
                for call in await registry.active_calls():
                    await finish(call, hang_up=True)
                for task in tuple(guards):
                    task.cancel()
                if guards:
                    await asyncio.gather(*guards, return_exceptions=True)
            finally:
                if shutdown is not None:
                    await shutdown()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "alive"}

    @app.post("/events")
    async def incoming(request: Request) -> JSONResponse:
        await _authorize(eventgrid_auth, request.headers.get("authorization", ""))
        events = await _read_events(request)
        if (
            len(events) == 1
            and events[0].get("eventType") == "Microsoft.EventGrid.SubscriptionValidationEvent"
        ):
            data = events[0].get("data")
            code = data.get("validationCode") if isinstance(data, dict) else None
            if not isinstance(code, str) or not code or len(code) > 512:
                raise HTTPException(400, "Missing validation code")
            return JSONResponse({"validationResponse": code})
        for event in events:
            if event.get("eventType") == RECORDING_FILE_EVENT:
                topic = event.get("topic")
                if (
                    not isinstance(topic, str)
                    or topic.casefold() != settings.acs_resource_id.casefold()
                ):
                    raise HTTPException(400, "Unexpected recording event")
                log_recording_files(event)
                continue
            data = event.get("data")
            target = data.get("to") if isinstance(data, dict) else None
            if (
                event.get("eventType") != "Microsoft.Communication.IncomingCall"
                or not isinstance(event.get("topic"), str)
                or event["topic"].casefold() != settings.acs_resource_id.casefold()
                or not isinstance(data, dict)
                or not isinstance(target, dict)
                or target.get("rawId") != settings.target_raw_id
                or not isinstance(event.get("id"), str)
                or not isinstance(data.get("incomingCallContext"), str)
            ):
                raise HTTPException(400, "Unexpected incoming event")
            if not _is_recent(event.get("eventTime"), now=now()):
                logger.warning("Stale incoming event rejected")
                continue
            try:
                admission, call = await registry.admit(event["id"], data["incomingCallContext"])
            except ValueError as error:
                raise HTTPException(400, "Invalid incoming event") from error
            if admission is Admission.DUPLICATE:
                logger.info("Duplicate incoming event ignored")
                continue
            if admission is Admission.BUSY:
                raise HTTPException(503, "Gateway is at capacity")
            assert call is not None
            if await registry.begin_lookup(call):
                phone = _acs_caller_phone(data)
                source = data.get("from")
                kind = source.get("kind") if isinstance(source, dict) else None
                source_kind = (
                    kind
                    if kind in ("phoneNumber", "communicationUser", "microsoftTeamsUser")
                    else "other"
                    if kind is not None
                    else "missing"
                )
                phone_field = source.get("phoneNumber") if isinstance(source, dict) else None
                phone_value = phone_field.get("value") if isinstance(phone_field, dict) else None
                phone_e164 = is_valid_caller_phone(phone_value)
                raw_id = source.get("rawId") if isinstance(source, dict) else None
                raw_matches = (
                    isinstance(raw_id, str)
                    and isinstance(phone_value, str)
                    and raw_id.removeprefix("4:") == phone_value
                )
                logger.debug(
                    "Caller source: call=%s kind=%s phone_valid=%s phone_e164=%s "
                    "raw_id_present=%s raw_id_matches=%s",
                    call.diagnostic_id,
                    source_kind,
                    phone is not None,
                    phone_e164,
                    isinstance(source, dict) and "rawId" in source,
                    raw_matches,
                )
                if settings.log_caller_id and phone is not None:
                    logger.debug(
                        "Validated ACS caller ID: call=%s phone=***%s",
                        call.diagnostic_id, phone[-4:],
                    )
                if phone is None:
                    await registry.complete_lookup(call, "invalid")
                elif caller_lookup is None:
                    await registry.complete_lookup(call, "unavailable")
                else:
                    try:
                        result = await asyncio.wait_for(
                            caller_lookup.lookup_caller_greeting(phone), timeout=5
                        )
                        outcome = getattr(result, "outcome", None)
                        outcome = getattr(outcome, "value", outcome)
                        name = getattr(result, "greeting_name", None)
                        if outcome == "matched":
                            await registry.complete_lookup(
                                call, "matched", name, trusted_caller_phone=phone
                            )
                        elif outcome in {"not_found", "ambiguous", "invalid"}:
                            await registry.complete_lookup(call, outcome)
                        else:
                            await registry.complete_lookup(call, "unavailable")
                    except asyncio.CancelledError:
                        await registry.close(call)
                        raise
                    except (TimeoutError, ValueError):
                        logger.warning("Caller lookup failed or returned invalid data")
                        await registry.complete_lookup(call, "unavailable")
                    finally:
                        if not call.lookup_complete.is_set():
                            await registry.close(call)
                logger.debug(
                    "Caller lookup completed: call=%s outcome=%s",
                    call.diagnostic_id,
                    call.greeting_outcome,
                )
            base_url = settings.public_url.rstrip("/")
            media_url = "wss://" + urlsplit(base_url).netloc + f"/media/{call.handle}"
            try:
                span = (
                    telemetry.span("gateway.call.answer", call_id=call.diagnostic_id)
                    if telemetry is not None
                    else nullcontext()
                )
                with span:
                    connection_id = await asyncio.wait_for(
                        acs.answer(
                            data["incomingCallContext"],
                            f"{base_url}/callbacks/{call.handle}",
                            media_url,
                        ),
                        timeout=settings.answer_timeout,
                    )
            except (AzureError, TimeoutError, RuntimeError) as error:
                await registry.close(call)
                logger.error("Incoming call answer failed")
                raise HTTPException(502, "Call answer failed") from error
            if not await registry.bind_answer(call, connection_id):
                try:
                    await asyncio.wait_for(acs.hang_up(connection_id), timeout=10)
                except (AzureError, TimeoutError):
                    logger.error("Unbound call hangup failed")
                await registry.close(call)
                raise HTTPException(409, "Call connection could not be bound")
            task = asyncio.create_task(guard(call))
            guards.add(task)
            task.add_done_callback(guards.discard)
        return JSONResponse({"accepted": True})

    @app.post("/callbacks/{handle}")
    async def callback(handle: str, request: Request) -> JSONResponse:
        await _authorize(acs_auth, request.headers.get("authorization", ""))
        events = await _read_events(request)
        for event in events:
            data = event.get("data")
            connection_id = data.get("callConnectionId") if isinstance(data, dict) else None
            event_type = event.get("type")
            if not isinstance(connection_id, str) or not isinstance(event_type, str):
                raise HTTPException(400, "Invalid call event")
            call = await registry.match(handle, connection_id)
            # Logged before the lookup check: media cleanup can close the call first.
            if event_type == "Microsoft.Communication.CallDisconnected":
                result = data.get("resultInformation") if isinstance(data, dict) else None
                result = result if isinstance(result, dict) else {}
                code, sub_code = (
                    value if type(value) is int else None
                    for value in (result.get("code"), result.get("subCode"))
                )
                logger.info(
                    "ACS disconnect callback observed: call=%s code=%s sub_code=%s",
                    call.diagnostic_id if call else "already_closed",
                    code,
                    sub_code,
                )
            if event_type == RECORDING_STATE_EVENT:
                # The final state arrives after the call is gone; accept it either way.
                if call is not None:
                    record_state(call, data if isinstance(data, dict) else {})
                continue
            if call is None:
                raise HTTPException(404, "Unknown call")
            if event_type == "Microsoft.Communication.CallConnected":
                call.connected.set()
            elif event_type in {
                "Microsoft.Communication.CallDisconnected",
                "Microsoft.Communication.AnswerFailed",
            }:
                await finish(call, hang_up=False)
            elif event_type in {
                "Microsoft.Communication.CallTransferAccepted",
                "Microsoft.Communication.CallTransferFailed",
            }:
                operation = data.get("operationContext") if isinstance(data, dict) else None
                if not isinstance(operation, str) or not operation or len(operation) > 256:
                    raise HTTPException(400, "Invalid transfer event")
                if call.control is None:
                    raise HTTPException(409, "Call control unavailable")
                matched = await call.control.transfer_event(
                    connection_id,
                    operation,
                    accepted=event_type == "Microsoft.Communication.CallTransferAccepted",
                )
                if matched and event_type == "Microsoft.Communication.CallTransferAccepted":
                    await finish(call, hang_up=False)
                elif matched and call.media_closed.is_set():
                    logger.error("Transfer failed after media closed; spoken guidance unavailable")
                    await finish(call, hang_up=True)
                elif not matched:
                    logger.warning("Unmatched transfer callback ignored")
        return JSONResponse({"accepted": True})

    @app.websocket("/media/{handle}")
    async def media(websocket: WebSocket, handle: str) -> None:
        status = await asyncio.to_thread(
            acs_auth.authorize, websocket.headers.get("authorization", "")
        )
        if status != 200:
            logger.warning("Media connection rejected: ACS authentication returned %s", status)
            await websocket.close(code=1008)
            return
        connection_id = websocket.headers.get("x-ms-call-connection-id", "")
        if not connection_id:
            logger.warning("Media connection rejected: call connection header is missing")
            await websocket.close(code=1008)
            return
        call = await registry.match(handle, connection_id)
        if call is None:
            logger.warning("Media connection rejected: no matching active call")
            await websocket.close(code=1008)
            return
        if not await registry.attach_media(call):
            logger.warning("Media connection rejected: call already has media")
            await websocket.close(code=1008)
            return
        await websocket.accept()
        try:
            await relay(websocket, call)
        finally:
            call.media_closed.set()
            await finish(call, hang_up=True)

    return app
