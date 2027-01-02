from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from azure.core.credentials_async import AsyncTokenCredential
from fastapi import WebSocket, WebSocketDisconnect
from opentelemetry.trace import INVALID_SPAN, Span
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from .call_control import ControlState
from .calls import Call
from .messages import guidance, spoken
from .telemetry import GatewayTelemetry

logger = logging.getLogger("gateway")
_TRANSFER_STATES = frozenset(
    {ControlState.TRANSFERRING, ControlState.TRANSFER_ACCEPTED, ControlState.TRANSFER_UNKNOWN}
)
_FRAME_BYTES = 960
_FRAME_SECONDS = 0.02
_CATCHUP_FRAME_SECONDS = 0.016
# Queued input absorbs late ACS frames. Catch up only when it outgrows this cushion, then drain
# to the floor; draining on any queued frame inserts silence into the caller's speech.
_CATCHUP_START_FRAMES = 5
_CATCHUP_STOP_FRAMES = 2
# Longest pause kept between sounds in audio queued during call startup.
_STARTUP_QUIET_FRAMES = 10
_PCM_BYTES_PER_MS = 48
# Peak PCM16 amplitude above which a frame counts as speech rather than silence or noise.
_SPEECH_PEAK = 500
# Longer than "Okay." or "Sounds good.", so a lead-in alone cannot pass as the announcement.
_UTTERANCE_MIN_MS = 1200
_UTTERANCE_QUIET_MS = 1500
_SILENCE = bytes(_FRAME_BYTES)
_MAX_MESSAGE = 65536
_MAX_INPUT_FRAMES = 750
_MAX_OUTPUT_FRAMES = 1500
_MAX_STARTUP_EVENTS = 100
_MAX_STARTUP_BYTES = 262144
_APPEND_TIMEOUT = 4.0
_LOOKUP_WAIT = 5.0


class LiveConnection(Protocol):
    async def send(self, message: str) -> None: ...
    async def recv(self) -> str | bytes: ...


GuardedSend = Callable[[dict[str, Any], Callable[[], bool]], Awaitable[bool]]


class LiveEventSender:
    def __init__(self, live: LiveConnection) -> None:
        self._live = live
        self._lock = asyncio.Lock()

    async def send(self, event: dict[str, Any]) -> None:
        await self.send_if(event, lambda: True)

    async def send_if(self, event: dict[str, Any], allowed: Callable[[], bool]) -> bool:
        async with self._lock:
            if not allowed():
                return False
            await self._live.send(json.dumps(event))
            return True


class Delegation(Protocol):
    async def created(
        self, event: dict[str, Any], send: Callable[[dict[str, Any]], Awaitable[None]]
    ) -> None: ...
    async def close(self) -> None: ...


class TranscriptObserver(Protocol):
    def feed(self, event: dict[str, Any]) -> None: ...
    async def run(self) -> None: ...
    async def close(self) -> None: ...


@runtime_checkable
class OutputTranscriptObserver(Protocol):
    def feed_output(self, event: dict[str, Any]) -> None: ...


@runtime_checkable
class WorkflowDelegationProvider(Protocol):
    delegation: Delegation


class FoundryLiveConnector:
    def __init__(
        self, endpoint: str, agent_name: str, agent_version: str, credential: AsyncTokenCredential
    ) -> None:
        parsed = urlsplit(endpoint.rstrip("/"))
        project = parsed.path.removeprefix("/api/projects/")
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or not parsed.path.startswith("/api/projects/")
            or not project
            or "/" in project
            or not agent_name.strip()
            or not agent_version.isdigit()
            or int(agent_version) < 1
        ):
            raise ValueError("Invalid Foundry project endpoint, agent name, or version")
        path = (
            f"{parsed.path}/agents/{quote(agent_name, safe='')}"
            "/endpoint/protocols/voice/live/sessions"
        )
        # No `store` parameter: it would override the agent definition's recording setting.
        query = urlencode({"api-version": "v1", "agent_version_override": agent_version})
        self.url = urlunsplit(("wss", parsed.netloc, path, query, ""))
        self.credential = credential

    @asynccontextmanager
    async def open(self, greeting_suffix: str | None = None) -> AsyncIterator[LiveConnection]:
        token = await self.credential.get_token("https://ai.azure.com/.default")
        url = self.url
        if greeting_suffix is not None:
            structured_inputs = json.dumps({"greeting_suffix": greeting_suffix})
            url = f"{url}&{urlencode({'structured_inputs': structured_inputs})}"
        async with AsyncExitStack() as stack:
            try:
                connection = await stack.enter_async_context(
                    connect(
                        url,
                        additional_headers={
                            "Authorization": f"Bearer {token.token}",
                            "Foundry-Features": "VoiceAgents=V1Preview",
                        },
                        open_timeout=15,
                        close_timeout=3,
                        max_size=_MAX_MESSAGE,
                        max_queue=32,
                    )
                )
            except (WebSocketException, OSError, TimeoutError):
                raise RuntimeError("Foundry Live connection failed") from None
            yield connection


def _json_object(raw: str | bytes) -> dict[str, Any]:
    if len(raw) > _MAX_MESSAGE:
        raise ValueError("Media message is too large")
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError("Invalid media JSON") from error
    if not isinstance(value, dict):
        raise ValueError("Expected media object")
    return value


async def _append_caller_context(
    live: LiveConnection, name: str, diagnostic_id: str = "unknown"
) -> list[dict[str, Any]] | None:
    event_id = str(uuid4())
    buffered: list[dict[str, Any]] = []
    buffered_bytes = 0
    silence_task: asyncio.Task[None] | None = None

    async def send_silence() -> None:
        # Foundry may wait for input audio before acknowledging appended context.
        message = json.dumps(
            {"type": "session.input_audio.append", "audio": base64.b64encode(_SILENCE).decode()}
        )
        while True:
            await live.send(message)
            await asyncio.sleep(_FRAME_SECONDS)

    try:
        async with asyncio.timeout(_APPEND_TIMEOUT):
            await live.send(
                json.dumps(
                    {
                        "type": "session.thinking.append",
                        "event_id": event_id,
                        "delegation_id": None,
                        "content": guidance("caller_context", name=name),
                    }
                )
            )
            silence_task = asyncio.create_task(send_silence())
            while True:
                raw = await live.recv()
                event = _json_object(raw)
                kind = event.get("type")
                if kind == "session.thinking.appended" and event.get("client_event_id") == event_id:
                    logger.debug(
                        "Caller context acknowledged: call=%s buffered_events=%s",
                        diagnostic_id,
                        len(buffered),
                    )
                    return buffered
                if kind in {"error", "session.closed"}:
                    logger.debug("Caller context ended: call=%s reason=%s", diagnostic_id, kind)
                    return None
                buffered_bytes += len(raw)
                if len(buffered) >= _MAX_STARTUP_EVENTS or buffered_bytes > _MAX_STARTUP_BYTES:
                    logger.debug("Caller context buffer limit exceeded: call=%s", diagnostic_id)
                    return None
                buffered.append(event)
    except TimeoutError:
        logger.debug("Caller context acknowledgment timed out: call=%s", diagnostic_id)
        return None
    except (ConnectionClosed, ValueError):
        logger.debug("Caller context acknowledgment unavailable: call=%s", diagnostic_id)
        return None
    finally:
        if silence_task is not None:
            silence_task.cancel()
            result = (await asyncio.gather(silence_task, return_exceptions=True))[0]
            if isinstance(result, Exception):
                logger.warning("Startup silence stream failed: call=%s", diagnostic_id)


def _decode_audio(value: object) -> bytes:
    if not isinstance(value, str) or len(value) > _MAX_MESSAGE:
        raise ValueError("Invalid encoded audio")
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as error:
        raise ValueError("Invalid encoded audio") from error
    if not data or len(data) % 2:
        raise ValueError("Invalid PCM audio length")
    return data


def _field(value: dict[str, Any], lower: str, upper: str) -> Any:
    return value.get(lower, value.get(upper))


def _check_metadata(frame: dict[str, Any]) -> None:
    metadata = _field(frame, "audioMetadata", "AudioMetadata")
    if (
        _field(frame, "kind", "Kind") != "AudioMetadata"
        or not isinstance(metadata, dict)
        or _field(metadata, "encoding", "Encoding") != "PCM"
        or _field(metadata, "sampleRate", "SampleRate") != 24000
        or _field(metadata, "channels", "Channels") != 1
        or _field(metadata, "length", "Length") != _FRAME_BYTES
    ):
        raise ValueError("ACS media format is not 24-kHz mono PCM")


def _acs_audio(frame: dict[str, Any]) -> bytes:
    if _field(frame, "kind", "Kind") != "AudioData":
        raise ValueError("Unexpected ACS media frame")
    audio = _field(frame, "audioData", "AudioData")
    if not isinstance(audio, dict):
        raise ValueError("Missing ACS audio data")
    encoded = _field(audio, "data", "Data")
    if encoded is None and _field(audio, "silent", "Silent") is True:
        return _SILENCE
    data = _decode_audio(encoded)
    if len(data) != _FRAME_BYTES:
        raise ValueError("Unexpected ACS audio frame length")
    return data


def _log_disconnect(error: WebSocketDisconnect | ConnectionClosed, call_id: str) -> None:
    if isinstance(error, WebSocketDisconnect):
        source, code = "acs", error.code
    else:
        source, code = "live", error.rcvd.code if error.rcvd else None
    logger.info("Call media disconnected: call=%s source=%s code=%s", call_id, source, code)


def _cancel_reason(call: Call, acs_reader: asyncio.Task[None]) -> str:
    """Why the bridge was stopped from outside: ACS left, or the call was closed."""
    if acs_reader.done() and not acs_reader.cancelled():
        error = acs_reader.exception()
        expected = (WebSocketDisconnect, ConnectionClosed)
        return "remote_disconnect" if isinstance(error, expected) or error is None else "error"
    return "remote_disconnect" if call.closed.is_set() else "cancelled"


def _record_end(span: Span, call: Call, ended: str) -> None:
    state = call.control.state if call.control is not None else None
    if state is not None:
        span.set_attribute("app.call.control_state", state.value)
    # A hangup or transfer we started explains the disconnect that follows it.
    if ended != "error" and state is not None:
        if state.value.startswith("hangup_"):
            ended = "gateway_hangup"
        elif state in _TRANSFER_STATES:
            ended = "transfer"
    span.set_attribute("app.call.end_reason", ended)


class PlaybackInterrupted(RuntimeError):
    """Caller input interrupted a playback generation."""


class Playback:
    def __init__(
        self,
        websocket: WebSocket,
        diagnostic_id: str = "unknown",
        greeting_protection_seconds: float = 0,
    ) -> None:
        self._websocket = websocket
        self._diagnostic_id = diagnostic_id
        self._greeting_protection_seconds = greeting_protection_seconds
        self._greeting_started_at: float | None = None
        self._first_frame_sent = False
        self._first_non_silent_frame_sent = False
        self._queue: asyncio.Queue[tuple[int, bytes, float, int | None, float]] = asyncio.Queue(
            maxsize=_MAX_OUTPUT_FRAMES
        )
        self._generation = 0
        self._lock = asyncio.Lock()
        self._playing_until = 0.0
        self._last_end_ms: int | None = None
        self._interrupted = asyncio.Event()
        self._progress = asyncio.Event()
        self._sent_end_ms: int | None = None
        self._pending = False
        self._output_bytes = 0
        self._untimed_margin_ms = 0
        self._untimed_audio_seen = False
        self._sent_ms = 0.0
        self._utterance_start_ms: float | None = None
        self._utterance_voiced_ms = 0.0
        self._quiet_ms = 0.0
        self._voiced_frames = 0

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def position(self) -> float:
        """Milliseconds of audio sent so far."""
        return self._sent_ms

    def _track_speech(self, data: bytes) -> None:
        duration = len(data) / _PCM_BYTES_PER_MS
        samples = memoryview(data)[: len(data) // 2 * 2].cast("h")
        if max(map(abs, samples), default=0) > _SPEECH_PEAK:
            if self._utterance_start_ms is None or self._quiet_ms >= _UTTERANCE_QUIET_MS:
                self._utterance_start_ms = self._sent_ms
                self._utterance_voiced_ms = 0.0
            self._utterance_voiced_ms += duration
            self._quiet_ms = 0.0
            self._voiced_frames += 1
        else:
            self._quiet_ms += duration
        self._sent_ms += duration

    def _spoken_then_quiet(self, after_ms: float, min_voiced_ms: float) -> bool:
        return (
            self._utterance_start_ms is not None
            and self._utterance_start_ms >= after_ms
            and self._utterance_voiced_ms >= min_voiced_ms
            and self._quiet_ms >= _UTTERANCE_QUIET_MS
        )

    async def wait_through(
        self, end_ms: int | None, *, generation: int, spoken_after: float | None = None,
        min_voiced_ms: float = _UTTERANCE_MIN_MS,
    ) -> None:
        """Wait for audio through a boundary to be sent and its duration to elapse.

        Transcript boundaries can run seconds ahead of the audio, so an utterance that
        started after `spoken_after` and has since gone quiet also completes the wait.
        """
        if type(end_ms) is not int or end_ms < 0 or type(generation) is not int or generation < 0:
            raise ValueError("invalid playback boundary")
        loop = asyncio.get_running_loop()
        started = loop.time()
        outcome = "cancelled"
        boundary_playing_until: float | None = None
        try:
            while True:
                if generation != self._generation:
                    outcome = "interrupted"
                    raise PlaybackInterrupted("playback was interrupted")
                if spoken_after is not None and self._spoken_then_quiet(
                    spoken_after, min_voiced_ms
                ):
                    outcome = "completed_quiet"
                    return
                delay: float | None = None
                # Untimed PCM needs one native chunk beyond the approximate token boundary.
                if (
                    boundary_playing_until is None
                    and end_ms is not None
                    and self._sent_end_ms is not None
                    and self._sent_end_ms >= end_ms + self._untimed_margin_ms
                ):
                    # Later continuous output must not extend the requested boundary's drain.
                    boundary_playing_until = self._playing_until
                if boundary_playing_until is not None:
                    delay = boundary_playing_until - loop.time()
                    if delay <= 0:
                        outcome = "completed"
                        return
                self._progress.clear()
                try:
                    if delay is None:
                        await self._progress.wait()
                    else:
                        await asyncio.wait_for(self._progress.wait(), timeout=delay)
                except TimeoutError:
                    continue
        finally:
            logger.log(
                logging.WARNING if outcome == "cancelled" else logging.DEBUG,
                "Playback drain progress: call=%s outcome=%s clock_mode=%s target_end_ms=%s "
                "trailing_margin_ms=%d received_end_ms=%s sent_end_ms=%s "
                "boundary_shortfall_ms=%s queued_frames=%d pending_frame=%s "
                "playback_remaining_ms=%.1f boundary_playback_remaining_ms=%s "
                "elapsed_ms=%.1f generation=%d expected_generation=%d",
                self._diagnostic_id, outcome,
                "sample_count" if self._untimed_margin_ms else "native",
                end_ms, self._untimed_margin_ms, self._last_end_ms, self._sent_end_ms,
                (
                    max(0, end_ms + self._untimed_margin_ms - self._sent_end_ms)
                    if self._sent_end_ms is not None and end_ms is not None else None
                ),
                self._queue.qsize(), self._pending,
                max(0, self._playing_until - loop.time()) * 1000,
                (
                    round(max(0, boundary_playing_until - loop.time()) * 1000, 1)
                    if boundary_playing_until is not None else None
                ),
                (loop.time() - started) * 1000, self._generation, generation,
            )

    async def wait_for_quiet(self, seconds: float, wanted: Callable[[], bool]) -> bool:
        """Wait until neither side has spoken for `seconds`; stop if no longer wanted.

        Caller speech advances the generation and agent speech sends voiced frames.
        """
        loop = asyncio.get_running_loop()
        activity: tuple[int, int] | None = None
        quiet_since = loop.time()
        while wanted():
            current = (self._generation, self._voiced_frames)
            if current != activity:
                activity, quiet_since = current, loop.time()
            elif loop.time() - quiet_since >= seconds:
                return True
            await asyncio.sleep(min(0.1, seconds))
        return False

    def append(self, data: bytes, start_ms: object, end_ms: object) -> None:
        if start_ms is None and end_ms is None:
            # Managed Live emits continuous PCM from the session origin, including silence.
            output_bytes = self._output_bytes + len(data)
            end_ms = output_bytes // _PCM_BYTES_PER_MS
            untimed_margin_ms = max(
                self._untimed_margin_ms,
                (len(data) + _PCM_BYTES_PER_MS - 1) // _PCM_BYTES_PER_MS,
            )
            gap = 0.0
        else:
            if (
                type(start_ms) is not int
                or type(end_ms) is not int
                or start_ms < 0
                or end_ms <= start_ms
                or (self._last_end_ms is not None and start_ms < self._last_end_ms)
            ):
                raise ValueError("Invalid output audio timeline")
            gap = (
                max(0, start_ms - self._last_end_ms) / 1000
                if self._last_end_ms is not None
                else 0.0
            )
            output_bytes = end_ms * _PCM_BYTES_PER_MS
            untimed_margin_ms = 0
        chunks = [
            data[offset : offset + _FRAME_BYTES] for offset in range(0, len(data), _FRAME_BYTES)
        ]
        if self._queue.qsize() + len(chunks) > self._queue.maxsize:
            raise RuntimeError(
                f"Output audio queue overflow: queued={self._queue.qsize()} "
                f"incoming={len(chunks)} limit={self._queue.maxsize} frames"
            )
        received_at = asyncio.get_running_loop().time()
        for index, chunk in enumerate(chunks):
            boundary = end_ms if index == len(chunks) - 1 and type(end_ms) is int else None
            self._queue.put_nowait(
                (self._generation, chunk, gap if index == 0 else 0.0, boundary, received_at)
            )
        self._last_end_ms = end_ms
        self._output_bytes = output_bytes
        self._untimed_margin_ms = untimed_margin_ms
        if untimed_margin_ms and not self._untimed_audio_seen:
            self._untimed_audio_seen = True
            logger.info(
                "Untimed Live output uses continuous PCM sample clock: call=%s chunk_ms=%d",
                self._diagnostic_id, untimed_margin_ms,
            )

    def _greeting_protected(self) -> bool:
        if self._greeting_protection_seconds <= 0:
            return False
        # Also protect the queued greeting before its first audible frame is sent.
        if self._greeting_started_at is None:
            return True
        elapsed = asyncio.get_running_loop().time() - self._greeting_started_at
        return elapsed < self._greeting_protection_seconds

    async def interrupt(self) -> None:
        if self._greeting_protected():
            return
        async with self._lock:
            idle = (
                self._queue.empty()
                and not self._pending
                and asyncio.get_running_loop().time() >= self._playing_until
            )
            self._generation += 1
            self._interrupted.set()
            self._interrupted = asyncio.Event()
            self._sent_end_ms = None
            self._progress.set()
            if idle:
                return
            logger.debug("Playback interrupted: call=%s", self._diagnostic_id)
            while not self._queue.empty():
                self._queue.get_nowait()
            await self._websocket.send_json(
                {"Kind": "StopAudio", "AudioData": None, "StopAudio": {}}
            )
            self._playing_until = 0

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        next_frame = loop.time()
        while True:
            generation, data, gap, boundary, received_at = await self._queue.get()
            self._pending = True
            try:
                if generation != self._generation:
                    continue
                interrupted = self._interrupted
                delay = max(0, next_frame + gap - loop.time())
                if delay:
                    try:
                        await asyncio.wait_for(interrupted.wait(), timeout=delay)
                        continue
                    except TimeoutError:
                        pass
                async with self._lock:
                    if generation != self._generation:
                        continue
                    await self._websocket.send_json(
                        {
                            "Kind": "AudioData",
                            "AudioData": {"Data": base64.b64encode(data).decode("ascii")},
                            "StopAudio": None,
                        }
                    )
                    if not self._first_frame_sent:
                        self._first_frame_sent = True
                        logger.debug("First audio frame sent: call=%s", self._diagnostic_id)
                    if not self._first_non_silent_frame_sent and any(data):
                        self._first_non_silent_frame_sent = True
                        self._greeting_started_at = loop.time()
                        logger.debug(
                            "First non-silent audio frame sent: call=%s", self._diagnostic_id
                        )
                    duration = len(data) / 48000
                    self._playing_until = max(self._playing_until, loop.time()) + duration
                    # Preserve cadence instead of adding each send's overhead to the next frame.
                    next_frame = max(next_frame + gap + duration, loop.time())
                    if boundary is not None:
                        self._sent_end_ms = boundary
                    utterance = self._utterance_start_ms
                    self._track_speech(data)
                    if self._utterance_start_ms != utterance:
                        logger.debug(
                            "Speech playback started: call=%s queued_ms=%.0f",
                            self._diagnostic_id, (loop.time() - received_at) * 1000,
                        )
                    self._progress.set()
            finally:
                self._pending = False


def _trim_startup_silence(input_queue: asyncio.Queue[bytes]) -> int:
    """Shorten quiet stretches in audio queued before the Live session was ready.

    The backlog drains only slightly faster than real time, so dead air left in it delays
    GPT-Live's replies well into the call. Speech is kept. Returns the frames dropped.
    """
    dropped = quiet = 0
    for _ in range(input_queue.qsize()):
        frame = input_queue.get_nowait()
        loud = max(map(abs, memoryview(frame).cast("h")), default=0) > _SPEECH_PEAK
        quiet = 0 if loud else quiet + 1
        if quiet > _STARTUP_QUIET_FRAMES:
            dropped += 1
        else:
            input_queue.put_nowait(frame)
    return dropped


class LiveMediaRelay:
    def __init__(
        self,
        connector: FoundryLiveConnector,
        workflow_observer_factory: Callable[
            [Call, GuardedSend, Playback], TranscriptObserver
        ] | None = None,
        greeting_protection_seconds: float = 0,
        telemetry: GatewayTelemetry | None = None,
        start_recording: Callable[[Call], Awaitable[None]] | None = None,
    ) -> None:
        self.connector = connector
        self.telemetry = telemetry or GatewayTelemetry()
        self.start_recording = start_recording
        self.workflow_observer_factory = workflow_observer_factory
        self.greeting_protection_seconds = greeting_protection_seconds

    async def __call__(self, websocket: WebSocket, call: Call) -> None:
        _check_metadata(_json_object(await asyncio.wait_for(websocket.receive_text(), timeout=10)))
        if call.closed.is_set():
            return
        input_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=_MAX_INPUT_FRAMES)
        ready = asyncio.Event()
        recording = (
            asyncio.ensure_future(self.start_recording(call))
            if self.start_recording is not None
            else None
        )

        async def read_acs() -> None:
            non_silent_seen = False
            while True:
                frame = _acs_audio(_json_object(await websocket.receive_text()))
                if not non_silent_seen and frame != _SILENCE:
                    non_silent_seen = True
                    logger.debug("First non-silent ACS audio: call=%s", call.diagnostic_id)
                # Leading digital silence does not need to delay the live session.
                if not ready.is_set() and input_queue.empty() and frame == _SILENCE:
                    continue
                try:
                    input_queue.put_nowait(frame)
                except asyncio.QueueFull as error:
                    raise RuntimeError("Input audio queue overflow") from error

        async def run_live() -> None:
            if call.lookup_started and not call.lookup_complete.is_set():
                try:
                    await asyncio.wait_for(call.lookup_complete.wait(), timeout=_LOOKUP_WAIT)
                except TimeoutError:
                    logger.warning("Caller lookup timed out; using generic greeting")
            # GPT-Live greets as soon as the session opens, so record first.
            if recording is not None:
                await recording
            if call.closed.is_set():
                return
            name = call.greeting_name if call.greeting_outcome == "matched" else None
            for attempt in range(2 if name is not None else 1):
                personalized = name is not None and attempt == 0
                logger.debug(
                    "Opening Live session: call=%s personalized=%s",
                    call.diagnostic_id,
                    personalized,
                )
                context = (
                    self.connector.open(spoken("greeting_personalized", name=name))
                    if personalized
                    else self.connector.open()
                )
                async with context as live:
                    if call.closed.is_set():
                        return
                    event = _json_object(await asyncio.wait_for(live.recv(), timeout=15))
                    session = event.get("session")
                    delegation_settings = (
                        session.get("delegation") if isinstance(session, dict) else None
                    )
                    if (
                        event.get("type") != "session.started"
                        or not isinstance(delegation_settings, dict)
                        or delegation_settings.get("type") != "client"
                    ):
                        raise RuntimeError("Foundry did not start a client-delegation session")
                    logger.debug(
                        "Live session started: call=%s conversation=%s",
                        call.diagnostic_id,
                        event.get("conversation_id"),
                    )
                    buffered: list[dict[str, Any]] = []
                    if personalized:
                        assert name is not None
                        pending = await _append_caller_context(live, name, call.diagnostic_id)
                        if pending is None:
                            logger.warning(
                                "Caller context was not acknowledged; using generic greeting"
                            )
                            try:
                                await asyncio.wait_for(
                                    live.send(json.dumps({"type": "session.close"})), timeout=2
                                )
                            except (ConnectionClosed, TimeoutError):
                                logger.warning("Provisional session close was not confirmed")
                            continue
                        buffered = pending
                    ready.set()
                    cancelled: asyncio.CancelledError | None = None
                    with self.telemetry.call(
                        call_id=call.diagnostic_id,
                        conversation_id=session.get("id") if isinstance(session, dict) else None,
                    ) as span:
                        ended = "error"
                        try:
                            ended = await self._run(
                                websocket, live, input_queue, buffered, call, span
                            )
                        except asyncio.CancelledError as error:
                            # Cancellation is how a normal hangup stops this task.
                            cancelled = error
                            ended = _cancel_reason(call, acs_reader)
                        finally:
                            _record_end(span, call, ended)
                    if cancelled is not None:
                        raise cancelled
                    return

        acs_reader = asyncio.create_task(read_acs())
        tasks = {
            acs_reader,
            asyncio.create_task(run_live()),
            asyncio.create_task(call.closed.wait()),
        }
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    task.result()
                except (WebSocketDisconnect, ConnectionClosed) as error:
                    _log_disconnect(error, call.diagnostic_id)
        finally:
            if recording is not None:
                tasks.add(recording)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(
        self,
        websocket: WebSocket,
        live: LiveConnection,
        input_queue: asyncio.Queue[bytes],
        buffered: list[dict[str, Any]],
        call: Call,
        span: Span = INVALID_SPAN,
    ) -> str:
        """Bridge audio until one side stops, returning which side ended the call."""
        diagnostic_id = call.diagnostic_id
        sender = LiveEventSender(live)
        send = sender.send
        playback = Playback(websocket, diagnostic_id, self.greeting_protection_seconds)
        observer: TranscriptObserver | None = None
        if self.workflow_observer_factory is not None:
            observer = self.workflow_observer_factory(call, sender.send_if, playback)
        delegation = (
            observer.delegation
            if isinstance(observer, WorkflowDelegationProvider)
            else None
        )
        live_closed = asyncio.Event()
        input_frames = 0
        silence_inserted = 0
        trimmed = _trim_startup_silence(input_queue)
        logger.debug(
            "Startup input audio: call=%s queued_ms=%s trimmed_ms=%s",
            diagnostic_id, input_queue.qsize() * 20, trimmed * 20,
        )

        async def send_input() -> None:
            nonlocal input_frames, silence_inserted
            loop = asyncio.get_running_loop()
            deadline = loop.time()
            catching_up = False
            while True:
                await asyncio.sleep(max(0, deadline - loop.time()))
                if loop.time() - deadline > 0.2:
                    raise RuntimeError("Live input audio pacing missed its deadline")
                try:
                    audio = input_queue.get_nowait()
                except asyncio.QueueEmpty:
                    audio = _SILENCE
                    silence_inserted += 1
                input_frames += 1
                await send(
                    {
                        "type": "session.input_audio.append",
                        "audio": base64.b64encode(audio).decode(),
                    }
                )
                # Drain startup backlog without dropping caller audio.
                queued = input_queue.qsize()
                catching_up = queued > _CATCHUP_START_FRAMES or (
                    catching_up and queued > _CATCHUP_STOP_FRAMES
                )
                deadline += _CATCHUP_FRAME_SECONDS if catching_up else _FRAME_SECONDS

        async def read_live() -> None:
            events = iter(buffered)
            output_seen = False
            transcript_seen = False
            while True:
                event = next(events, None)
                if event is None:
                    event = _json_object(await live.recv())
                kind = event.get("type")
                if kind == "session.output_audio.delta":
                    if not output_seen:
                        output_seen = True
                        logger.debug("First Live audio received: call=%s", diagnostic_id)
                    playback.append(
                        _decode_audio(event.get("delta")),
                        event.get("start_ms"),
                        event.get("end_ms"),
                    )
                elif kind == "session.input_transcript.delta":
                    if not transcript_seen:
                        transcript_seen = True
                        logger.debug("First input transcript received: call=%s", diagnostic_id)
                    if observer is not None:
                        observer.feed(event)
                    await playback.interrupt()
                elif kind in {
                    "session.thinking.appended",
                    "session.commentary.appended",
                    "session.output_transcript.delta",
                }:
                    if isinstance(observer, OutputTranscriptObserver):
                        observer.feed_output(event)
                elif kind == "session.delegation.created" and delegation is not None:
                    await delegation.created(event, send)
                elif kind == "session.closed":
                    live_closed.set()
                    return
                elif kind == "error":
                    raise RuntimeError("Foundry Live reported an error")

        live_side = asyncio.create_task(read_live())
        tasks = {
            asyncio.create_task(send_input()),
            live_side,
            asyncio.create_task(playback.run()),
        }
        if observer is not None:
            tasks.add(asyncio.create_task(observer.run()))
        ended = "remote_disconnect"
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    task.result()
                    if task is live_side:
                        ended = "live_closed"
                except (WebSocketDisconnect, ConnectionClosed) as error:
                    if isinstance(error, ConnectionClosed):
                        ended = "live_closed"
                    _log_disconnect(error, diagnostic_id)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            span.set_attribute("app.media.input_frames", input_frames)
            span.set_attribute("app.media.input_silence_inserted", silence_inserted)
            try:
                if delegation is not None:
                    await delegation.close()
            finally:
                if observer is not None:
                    await observer.close()
            if not live_closed.is_set():
                try:
                    await asyncio.wait_for(send({"type": "session.close"}), timeout=2)
                    async with asyncio.timeout(3):
                        while _json_object(await live.recv()).get("type") != "session.closed":
                            pass
                except (ConnectionClosed, TimeoutError):
                    logger.warning("Foundry session close was not confirmed")
        return ended
