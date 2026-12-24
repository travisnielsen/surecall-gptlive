from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, Protocol
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from azure.core.credentials_async import AsyncTokenCredential
from fastapi import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed
from websockets.typing import Subprotocol

from .calls import Call

logger = logging.getLogger("surecall.gateway")
_FRAME_BYTES = 960
_FRAME_SECONDS = 0.02
_SILENCE = bytes(_FRAME_BYTES)
_MAX_MESSAGE = 65536
_MAX_INPUT_FRAMES = 250


class LiveConnection(Protocol):
    async def send(self, message: str) -> None: ...
    async def recv(self) -> str | bytes: ...


class Delegation(Protocol):
    def transcript(self, event: dict[str, Any]) -> None: ...
    def finished(self, event: dict[str, Any]) -> None: ...
    async def created(
        self, event: dict[str, Any], send: Callable[[dict[str, Any]], Awaitable[None]]
    ) -> None: ...
    async def close(self) -> None: ...


class NoDelegation:
    def transcript(self, event: dict[str, Any]) -> None:
        pass

    def finished(self, event: dict[str, Any]) -> None:
        pass

    async def created(
        self, event: dict[str, Any], send: Callable[[dict[str, Any]], Awaitable[None]]
    ) -> None:
        delegation = event.get("delegation")
        if not isinstance(delegation, dict) or delegation.get("target") != "client":
            raise RuntimeError("Unexpected delegation target")
        delegation_id = delegation.get("id")
        if not isinstance(delegation_id, str) or not delegation_id:
            raise RuntimeError("Invalid delegation ID")
        await send(
            {
                "type": "session.commentary.append",
                "delegation_id": delegation_id,
                "content": "The requested backend action is unavailable.",
            }
        )

    async def close(self) -> None:
        pass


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
        query = urlencode(
            {"api-version": "v1", "agent_version_override": agent_version, "store": "false"}
        )
        self.url = urlunsplit(("wss", parsed.netloc, path, query, ""))
        self.credential = credential

    @asynccontextmanager
    async def open(self) -> AsyncIterator[LiveConnection]:
        token = await self.credential.get_token("https://ai.azure.com/.default")
        async with connect(
            self.url,
            additional_headers={
                "Authorization": f"Bearer {token.token}",
                "Foundry-Features": "VoiceAgents=V1Preview",
            },
            subprotocols=[Subprotocol("live")],
            open_timeout=15,
            close_timeout=3,
            max_size=_MAX_MESSAGE,
            max_queue=32,
        ) as connection:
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


class Playback:
    def __init__(self, websocket: WebSocket) -> None:
        self._websocket = websocket
        self._queue: asyncio.Queue[tuple[int, bytes, float]] = asyncio.Queue(maxsize=50)
        self._generation = 0
        self._lock = asyncio.Lock()
        self._playing_until = 0.0
        self._last_end_ms: int | None = None
        self._interrupted = asyncio.Event()
        self._pending = False

    def append(self, data: bytes, start_ms: object, end_ms: object) -> None:
        if start_ms is None and end_ms is None:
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
        chunks = [
            data[offset : offset + _FRAME_BYTES] for offset in range(0, len(data), _FRAME_BYTES)
        ]
        if self._queue.qsize() + len(chunks) > self._queue.maxsize:
            raise RuntimeError("Output audio queue overflow")
        for index, chunk in enumerate(chunks):
            self._queue.put_nowait((self._generation, chunk, gap if index == 0 else 0.0))
        self._last_end_ms = end_ms if type(end_ms) is int else None

    async def interrupt(self) -> None:
        async with self._lock:
            if (
                self._queue.empty()
                and not self._pending
                and asyncio.get_running_loop().time() >= self._playing_until
            ):
                return
            self._generation += 1
            self._interrupted.set()
            self._interrupted = asyncio.Event()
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
            generation, data, gap = await self._queue.get()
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
                    duration = len(data) / 48000
                    self._playing_until = loop.time() + duration
                    next_frame = self._playing_until
            finally:
                self._pending = False


class LiveMediaRelay:
    def __init__(
        self,
        connector: FoundryLiveConnector,
        delegation_factory: Callable[[], Delegation] = NoDelegation,
    ) -> None:
        self.connector = connector
        self.delegation_factory = delegation_factory

    async def __call__(self, websocket: WebSocket, call: Call) -> None:
        _check_metadata(_json_object(await asyncio.wait_for(websocket.receive_text(), timeout=10)))
        if call.closed.is_set():
            return
        input_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=_MAX_INPUT_FRAMES)
        ready = asyncio.Event()

        async def read_acs() -> None:
            while True:
                frame = _acs_audio(_json_object(await websocket.receive_text()))
                # Leading digital silence does not need to delay the live session.
                if not ready.is_set() and input_queue.empty() and frame == _SILENCE:
                    continue
                try:
                    input_queue.put_nowait(frame)
                except asyncio.QueueFull as error:
                    raise RuntimeError("Input audio queue overflow") from error

        async def run_live() -> None:
            async with self.connector.open() as live:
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
                ready.set()
                await self._run(websocket, live, input_queue)

        tasks = {
            asyncio.create_task(read_acs()),
            asyncio.create_task(run_live()),
            asyncio.create_task(call.closed.wait()),
        }
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    task.result()
                except (WebSocketDisconnect, ConnectionClosed):
                    logger.info("Call media disconnected")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(
        self, websocket: WebSocket, live: LiveConnection, input_queue: asyncio.Queue[bytes]
    ) -> None:
        send_lock = asyncio.Lock()
        playback = Playback(websocket)
        delegation: Delegation = self.delegation_factory()
        live_closed = asyncio.Event()

        async def send(event: dict[str, Any]) -> None:
            async with send_lock:
                await live.send(json.dumps(event))

        async def send_input() -> None:
            loop = asyncio.get_running_loop()
            deadline = loop.time()
            while True:
                await asyncio.sleep(max(0, deadline - loop.time()))
                if loop.time() - deadline > 0.2:
                    raise RuntimeError("Live input audio pacing missed its deadline")
                try:
                    audio = input_queue.get_nowait()
                except asyncio.QueueEmpty:
                    audio = _SILENCE
                await send(
                    {
                        "type": "session.input_audio.append",
                        "audio": base64.b64encode(audio).decode(),
                    }
                )
                deadline += _FRAME_SECONDS

        async def read_live() -> None:
            while True:
                event = _json_object(await live.recv())
                kind = event.get("type")
                if kind == "session.output_audio.delta":
                    playback.append(
                        _decode_audio(event.get("delta")),
                        event.get("start_ms"),
                        event.get("end_ms"),
                    )
                elif kind == "session.input_transcript.delta":
                    delegation.transcript(event)
                    await playback.interrupt()
                elif kind == "session.delegation.created":
                    await delegation.created(event, send)
                elif kind == "session.delegation.done":
                    delegation.finished(event)
                elif kind == "session.closed":
                    live_closed.set()
                    return
                elif kind == "error":
                    raise RuntimeError("Foundry Live reported an error")

        tasks = {
            asyncio.create_task(send_input()),
            asyncio.create_task(read_live()),
            asyncio.create_task(playback.run()),
        }
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    task.result()
                except (WebSocketDisconnect, ConnectionClosed):
                    logger.info("Call media disconnected")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await delegation.close()
            if not live_closed.is_set():
                try:
                    await asyncio.wait_for(send({"type": "session.close"}), timeout=2)
                    async with asyncio.timeout(3):
                        while _json_object(await live.recv()).get("type") != "session.closed":
                            pass
                except (ConnectionClosed, TimeoutError):
                    logger.warning("Foundry session close was not confirmed")
