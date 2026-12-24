import asyncio
import base64
import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from websockets.exceptions import InvalidURI

from surecall_gateway.calls import Call
from surecall_gateway.media import (
    FoundryLiveConnector,
    LiveMediaRelay,
    Playback,
    _acs_audio,
    _append_caller_context,
    _check_metadata,
)


class FakeWebSocket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()

    async def receive_text(self):
        return await self.incoming.get()

    async def send_json(self, value):
        await self.outgoing.put(value)


class FakeLive:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()

    async def recv(self):
        return json.dumps(await self.incoming.get())

    async def send(self, raw):
        event = json.loads(raw)
        await self.outgoing.put(event)
        if event["type"] == "session.close":
            await self.incoming.put({"type": "session.closed"})


class FakeConnector:
    def __init__(self, live):
        self.live = live

    @asynccontextmanager
    async def open(self):
        yield self.live


class RecordingConnector:
    def __init__(self, *connections):
        self.connections = iter(connections)
        self.greetings = []

    @asynccontextmanager
    async def open(self, greeting_suffix=None):
        self.greetings.append(greeting_suffix)
        yield next(self.connections)


class GatewayMediaTests(unittest.IsolatedAsyncioTestCase):
    async def prepare_call(self, websocket, name=None):
        await websocket.incoming.put(
            json.dumps(
                {
                    "kind": "AudioMetadata",
                    "audioMetadata": {
                        "encoding": "PCM",
                        "sampleRate": 24000,
                        "channels": 1,
                        "length": 960,
                    },
                }
            )
        )
        call = Call("handle", "event", b"context", 0)
        call.lookup_started = True
        call.greeting_outcome = "matched" if name else "not_found"
        call.greeting_name = name
        call.lookup_complete.set()
        return call

    async def test_pcm_metadata_and_silent_frames(self):
        _check_metadata(
            {
                "kind": "AudioMetadata",
                "audioMetadata": {
                    "encoding": "PCM",
                    "sampleRate": 24000,
                    "channels": 1,
                    "length": 960,
                },
            }
        )
        self.assertEqual(
            _acs_audio({"kind": "AudioData", "audioData": {"silent": True}}), bytes(960)
        )
        with self.assertRaises(ValueError):
            _check_metadata({"kind": "AudioMetadata", "audioMetadata": {"sampleRate": 16000}})
        with self.assertRaises(ValueError):
            _acs_audio({"kind": "AudioData", "audioData": {"data": "not-base64"}})
        with self.assertRaises(ValueError):
            _acs_audio(
                {"kind": "AudioData", "audioData": {"data": base64.b64encode(b"x").decode()}}
            )

    async def test_live_session_streams_silence_audio_and_interrupts(self):
        ws = FakeWebSocket()
        live = FakeLive()
        relay = LiveMediaRelay(FakeConnector(live))
        call = Call("handle", "event", b"context", 0)
        await ws.incoming.put(
            json.dumps(
                {
                    "kind": "AudioMetadata",
                    "audioMetadata": {
                        "encoding": "PCM",
                        "sampleRate": 24000,
                        "channels": 1,
                        "length": 960,
                    },
                }
            )
        )
        await live.incoming.put(
            {"type": "session.started", "session": {"delegation": {"type": "client"}}}
        )
        task = asyncio.create_task(relay(ws, call))
        first = await asyncio.wait_for(live.outgoing.get(), timeout=1)
        self.assertEqual(first["type"], "session.input_audio.append")
        self.assertEqual(base64.b64decode(first["audio"]), bytes(960))
        audio = b"\x01\x00" * 480
        await ws.incoming.put(
            json.dumps(
                {
                    "kind": "AudioData",
                    "audioData": {"data": base64.b64encode(audio).decode(), "silent": False},
                }
            )
        )
        for _ in range(10):
            sent = await asyncio.wait_for(live.outgoing.get(), timeout=1)
            if base64.b64decode(sent["audio"]) == audio:
                break
        else:
            self.fail("Caller audio was not forwarded")
        await live.incoming.put(
            {
                "type": "session.output_audio.delta",
                "delta": base64.b64encode(audio * 5).decode(),
                "start_ms": 0,
                "end_ms": 100,
            }
        )
        output = await asyncio.wait_for(ws.outgoing.get(), timeout=1)
        self.assertEqual(output["Kind"], "AudioData")
        self.assertEqual(base64.b64decode(output["AudioData"]["Data"]), audio)
        await live.incoming.put(
            {
                "type": "session.input_transcript.delta",
                "delta": "wait",
                "start_ms": 10,
                "end_ms": 20,
            }
        )
        for _ in range(10):
            output = await asyncio.wait_for(ws.outgoing.get(), timeout=1)
            if output["Kind"] == "StopAudio":
                break
        else:
            self.fail("Interruption did not stop queued playback")
        call.closed.set()
        await asyncio.wait_for(task, timeout=1)

    async def test_playback_rejects_bad_timeline_and_overflow(self):
        playback = Playback(FakeWebSocket())
        playback.append(bytes(960), 0, 20)
        with self.assertRaises(ValueError):
            playback.append(bytes(960), 10, 30)
        with self.assertRaises(ValueError):
            playback.append(bytes(960), None, 30)
        with self.assertRaises(RuntimeError):
            playback.append(bytes(960 * 51), 20, 1040)

    async def test_playback_accepts_untimed_audio_and_preserves_order(self):
        websocket = FakeWebSocket()
        playback = Playback(websocket)
        player = asyncio.create_task(playback.run())
        first = b"\x01\x00" * 480
        second = b"\x02\x00" * 480
        try:
            playback.append(first, None, None)
            playback.append(second, None, None)
            sent_first = await asyncio.wait_for(websocket.outgoing.get(), timeout=1)
            sent_second = await asyncio.wait_for(websocket.outgoing.get(), timeout=1)
            self.assertEqual(base64.b64decode(sent_first["AudioData"]["Data"]), first)
            self.assertEqual(base64.b64decode(sent_second["AudioData"]["Data"]), second)
        finally:
            player.cancel()
            await asyncio.gather(player, return_exceptions=True)

    async def test_untimed_audio_can_be_interrupted(self):
        websocket = FakeWebSocket()
        playback = Playback(websocket)
        player = asyncio.create_task(playback.run())
        try:
            playback.append(bytes(960 * 5), None, None)
            self.assertEqual(
                (await asyncio.wait_for(websocket.outgoing.get(), 1))["Kind"], "AudioData"
            )
            await playback.interrupt()
            self.assertEqual(
                (await asyncio.wait_for(websocket.outgoing.get(), 1))["Kind"], "StopAudio"
            )
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(websocket.outgoing.get(), 0.1)
        finally:
            player.cancel()
            await asyncio.gather(player, return_exceptions=True)

    async def test_live_session_accepts_untimed_output_audio(self):
        ws = FakeWebSocket()
        live = FakeLive()
        call = Call("handle", "event", b"context", 0)
        await ws.incoming.put(
            json.dumps(
                {
                    "kind": "AudioMetadata",
                    "audioMetadata": {
                        "encoding": "PCM",
                        "sampleRate": 24000,
                        "channels": 1,
                        "length": 960,
                    },
                }
            )
        )
        await live.incoming.put(
            {"type": "session.started", "session": {"delegation": {"type": "client"}}}
        )
        audio = b"\x01\x00" * 480
        await live.incoming.put(
            {"type": "session.output_audio.delta", "delta": base64.b64encode(audio).decode()}
        )
        task = asyncio.create_task(LiveMediaRelay(FakeConnector(live))(ws, call))
        try:
            output = await asyncio.wait_for(ws.outgoing.get(), timeout=1)
            self.assertEqual(base64.b64decode(output["AudioData"]["Data"]), audio)
        finally:
            call.closed.set()
            await asyncio.wait_for(task, timeout=1)

    async def test_playback_preserves_output_gaps(self):
        websocket = FakeWebSocket()
        playback = Playback(websocket)
        player = asyncio.create_task(playback.run())
        try:
            playback.append(bytes(960), 0, 20)
            playback.append(bytes(960), 60, 80)
            await asyncio.wait_for(websocket.outgoing.get(), timeout=1)
            start = asyncio.get_running_loop().time()
            await asyncio.wait_for(websocket.outgoing.get(), timeout=1)
            self.assertGreaterEqual(asyncio.get_running_loop().time() - start, 0.045)
        finally:
            player.cancel()
            await asyncio.gather(player, return_exceptions=True)

    async def test_live_connector_pins_version_and_disables_storage(self):
        connector = FoundryLiveConnector(
            "https://foundry.example/api/projects/demo", "client-agent", "3", object()
        )
        query = parse_qs(urlsplit(connector.url).query)
        self.assertEqual(query["agent_version_override"], ["3"])
        self.assertEqual(query["store"], ["false"])

    async def test_live_connector_encodes_greeting_without_a_subprotocol(self):
        credential = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token="t")))
        connector = FoundryLiveConnector(
            "https://foundry.example/api/projects/demo", "client-agent", "3", credential
        )
        observed = {}

        @asynccontextmanager
        async def fake_connect(url, **kwargs):
            observed.update(url=url, kwargs=kwargs)
            yield FakeLive()

        with patch("surecall_gateway.media.connect", fake_connect):
            async with connector.open("How can I help you Ann?"):
                pass
        query = parse_qs(urlsplit(observed["url"]).query)
        self.assertEqual(
            json.loads(query["structured_inputs"][0]),
            {"greeting_suffix": "How can I help you Ann?"},
        )
        self.assertNotIn("subprotocols", observed["kwargs"])
        self.assertNotIn("structured_inputs", parse_qs(urlsplit(connector.url).query))

    async def test_connection_errors_do_not_expose_greeting_url(self):
        credential = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token="t")))
        connector = FoundryLiveConnector(
            "https://foundry.example/api/projects/demo", "client-agent", "3", credential
        )

        @asynccontextmanager
        async def fake_connect(url, **kwargs):
            raise InvalidURI(url, "invalid")
            yield

        with patch("surecall_gateway.media.connect", fake_connect):
            with self.assertRaisesRegex(RuntimeError, "^Foundry Live connection failed$") as caught:
                async with connector.open("How can I help you Ann?"):
                    pass
        self.assertTrue(caught.exception.__suppress_context__)

    async def test_context_append_buffers_until_matching_acknowledgment(self):
        live = FakeLive()
        pending = asyncio.create_task(_append_caller_context(live, "Ann"))
        sent = await asyncio.wait_for(live.outgoing.get(), 1)
        self.assertEqual(sent["type"], "session.thinking.append")
        self.assertIsNone(sent["delegation_id"])
        early_audio = {"type": "session.output_audio.delta", "delta": "AA=="}
        await live.incoming.put(early_audio)
        await live.incoming.put(
            {"type": "session.thinking.appended", "client_event_id": "unrelated"}
        )
        await asyncio.sleep(0)
        self.assertFalse(pending.done())
        await live.incoming.put(
            {"type": "session.thinking.appended", "client_event_id": sent["event_id"]}
        )
        buffered = await asyncio.wait_for(pending, 1)
        self.assertEqual(buffered[0], early_audio)

    async def test_context_append_fails_closed_on_error_and_timeout(self):
        live = FakeLive()
        await live.incoming.put({"type": "error"})
        self.assertIsNone(await _append_caller_context(live, "Ann"))
        with patch("surecall_gateway.media._APPEND_TIMEOUT", 0.01):
            self.assertIsNone(await _append_caller_context(FakeLive(), "Ann"))

    async def test_context_acknowledgment_can_arrive_while_sending_silence(self):
        live = FakeLive()
        pending = asyncio.create_task(_append_caller_context(live, "Ann"))
        try:
            append = await asyncio.wait_for(live.outgoing.get(), 1)
            silence = await asyncio.wait_for(live.outgoing.get(), 0.25)
            self.assertEqual(silence["type"], "session.input_audio.append")
            self.assertEqual(base64.b64decode(silence["audio"]), bytes(960))
            await live.incoming.put(
                {"type": "session.thinking.appended", "client_event_id": append["event_id"]}
            )
            self.assertEqual(await asyncio.wait_for(pending, 1), [])
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    async def test_startup_backlog_catches_up_without_dropping_caller_audio(self):
        ws = FakeWebSocket()
        live = FakeLive()
        call = await self.prepare_call(ws)
        audio = b"\x01\x00" * 480
        next_audio = b"\x02\x00" * 480

        def frame(data):
            return json.dumps(
                {"kind": "AudioData", "audioData": {"data": base64.b64encode(data).decode()}}
            )

        for _ in range(80):
            await ws.incoming.put(frame(audio))
        task = asyncio.create_task(LiveMediaRelay(FakeConnector(live))(ws, call))
        await asyncio.sleep(0.03)
        await live.incoming.put(
            {"type": "session.started", "session": {"delegation": {"type": "client"}}}
        )

        async def send_new_audio():
            for _ in range(40):
                await asyncio.sleep(0.02)
                await ws.incoming.put(frame(next_audio))

        producer = asyncio.create_task(send_new_audio())
        try:
            start = asyncio.get_running_loop().time()
            for expected in [audio] * 80 + [next_audio] * 40:
                event = await asyncio.wait_for(live.outgoing.get(), 1)
                self.assertEqual(base64.b64decode(event["audio"]), expected)
            self.assertLess(asyncio.get_running_loop().time() - start, 2.15)
            self.assertFalse(task.done())
        finally:
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
            call.closed.set()
            await asyncio.wait_for(task, 1)

    async def test_debug_logs_session_and_first_audio_without_caller_content(self):
        ws = FakeWebSocket()
        live = FakeLive()
        call = await self.prepare_call(ws, "Ann")
        await live.incoming.put(
            {"type": "session.started", "session": {"delegation": {"type": "client"}}}
        )
        audio = base64.b64encode(b"\x01\x00" * 480).decode()
        with self.assertLogs("surecall.gateway", level="DEBUG") as logs:
            task = asyncio.create_task(LiveMediaRelay(RecordingConnector(live))(ws, call))
            try:
                append = await asyncio.wait_for(live.outgoing.get(), 1)
                await live.incoming.put(
                    {"type": "session.thinking.appended", "client_event_id": append["event_id"]}
                )
                await live.incoming.put({"type": "session.output_audio.delta", "delta": audio})
                await asyncio.wait_for(ws.outgoing.get(), 1)
            finally:
                call.closed.set()
                await asyncio.wait_for(task, 1)
        output = "\n".join(logs.output)
        for message in (
            "personalized=True",
            "Live session started",
            "Caller context acknowledged",
            "First Live audio received",
            "First audio frame sent",
            "First non-silent audio frame sent",
        ):
            self.assertIn(message, output)
        self.assertNotIn("Ann", output)
        self.assertNotIn(audio, output)
        self.assertNotIn(call.handle, output)

    async def test_personalized_session_releases_audio_only_after_matching_ack(self):
        ws = FakeWebSocket()
        live = FakeLive()
        connector = RecordingConnector(live)
        call = await self.prepare_call(ws, "Ann")
        await live.incoming.put(
            {"type": "session.started", "session": {"delegation": {"type": "client"}}}
        )
        task = asyncio.create_task(LiveMediaRelay(connector)(ws, call))
        audio = b"\x01\x00" * 480
        try:
            append = await asyncio.wait_for(live.outgoing.get(), 1)
            self.assertEqual(connector.greetings, ["How can I help you Ann?"])
            await ws.incoming.put(
                json.dumps(
                    {"kind": "AudioData", "audioData": {"data": base64.b64encode(audio).decode()}}
                )
            )
            await live.incoming.put(
                {"type": "session.output_audio.delta", "delta": base64.b64encode(audio).decode()}
            )
            await live.incoming.put(
                {"type": "session.thinking.appended", "client_event_id": "wrong"}
            )
            await asyncio.sleep(0.03)
            self.assertTrue(ws.outgoing.empty())
            while not live.outgoing.empty():
                self.assertEqual(base64.b64decode(live.outgoing.get_nowait()["audio"]), bytes(960))
            await live.incoming.put(
                {"type": "session.thinking.appended", "client_event_id": append["event_id"]}
            )
            async with asyncio.timeout(1):
                while True:
                    first_input = await live.outgoing.get()
                    sent_audio = base64.b64decode(first_input["audio"])
                    if sent_audio == audio:
                        break
                    self.assertEqual(sent_audio, bytes(960))
            output = await asyncio.wait_for(ws.outgoing.get(), 1)
            self.assertEqual(base64.b64decode(output["AudioData"]["Data"]), audio)
        finally:
            call.closed.set()
            await asyncio.wait_for(task, 1)

    async def test_failed_personalization_discards_output_and_preserves_input_for_retry(self):
        ws = FakeWebSocket()
        provisional, generic = FakeLive(), FakeLive()
        connector = RecordingConnector(provisional, generic)
        call = await self.prepare_call(ws, "Ann")
        start = {"type": "session.started", "session": {"delegation": {"type": "client"}}}
        await provisional.incoming.put(start)
        await generic.incoming.put(start)
        task = asyncio.create_task(LiveMediaRelay(connector)(ws, call))
        input_audio = b"\x02\x00" * 480
        stale_audio = b"\x03\x00" * 480
        generic_audio = b"\x04\x00" * 480
        try:
            await asyncio.wait_for(provisional.outgoing.get(), 1)
            await ws.incoming.put(
                json.dumps(
                    {
                        "kind": "AudioData",
                        "audioData": {"data": base64.b64encode(input_audio).decode()},
                    }
                )
            )
            await provisional.incoming.put(
                {
                    "type": "session.output_audio.delta",
                    "delta": base64.b64encode(stale_audio).decode(),
                }
            )
            await asyncio.sleep(0.03)
            await provisional.incoming.put({"type": "error"})
            sent = await asyncio.wait_for(generic.outgoing.get(), 1)
            self.assertEqual(base64.b64decode(sent["audio"]), input_audio)
            self.assertEqual(connector.greetings, ["How can I help you Ann?", None])
            self.assertTrue(ws.outgoing.empty())
            await generic.incoming.put(
                {
                    "type": "session.output_audio.delta",
                    "delta": base64.b64encode(generic_audio).decode(),
                }
            )
            output = await asyncio.wait_for(ws.outgoing.get(), 1)
            self.assertEqual(base64.b64decode(output["AudioData"]["Data"]), generic_audio)
            async with asyncio.timeout(1):
                while True:
                    message = await provisional.outgoing.get()
                    if message["type"] == "session.close":
                        break
                    self.assertEqual(base64.b64decode(message["audio"]), bytes(960))
        finally:
            call.closed.set()
            await asyncio.wait_for(task, 1)

    async def test_concurrent_calls_do_not_accept_each_others_acknowledgment(self):
        websockets = [FakeWebSocket(), FakeWebSocket()]
        lives = [FakeLive(), FakeLive()]
        calls = [
            await self.prepare_call(websockets[0], "Ann"),
            await self.prepare_call(websockets[1], "Ben"),
        ]
        connectors = [RecordingConnector(live) for live in lives]
        for live in lives:
            await live.incoming.put(
                {"type": "session.started", "session": {"delegation": {"type": "client"}}}
            )
        tasks = [
            asyncio.create_task(LiveMediaRelay(connector)(ws, call))
            for connector, ws, call in zip(connectors, websockets, calls, strict=True)
        ]
        try:
            first, second = [await asyncio.wait_for(live.outgoing.get(), 1) for live in lives]
            self.assertNotEqual(first["event_id"], second["event_id"])
            caller_audio = b"\x02\x00" * 480
            await websockets[1].incoming.put(
                json.dumps(
                    {
                        "kind": "AudioData",
                        "audioData": {"data": base64.b64encode(caller_audio).decode()},
                    }
                )
            )
            await lives[1].incoming.put(
                {"type": "session.thinking.appended", "client_event_id": first["event_id"]}
            )
            await asyncio.sleep(0.03)
            while not lives[1].outgoing.empty():
                self.assertEqual(
                    base64.b64decode(lives[1].outgoing.get_nowait()["audio"]), bytes(960)
                )
            for live, sent in zip(lives, (first, second), strict=True):
                await live.incoming.put(
                    {"type": "session.thinking.appended", "client_event_id": sent["event_id"]}
                )
            self.assertEqual(
                (await asyncio.wait_for(lives[0].outgoing.get(), 1))["type"],
                "session.input_audio.append",
            )
            async with asyncio.timeout(1):
                while True:
                    message = await lives[1].outgoing.get()
                    self.assertEqual(message["type"], "session.input_audio.append")
                    sent_audio = base64.b64decode(message["audio"])
                    if sent_audio == caller_audio:
                        break
                    self.assertEqual(sent_audio, bytes(960))
            self.assertEqual(
                [connector.greetings for connector in connectors],
                [["How can I help you Ann?"], ["How can I help you Ben?"]],
            )
        finally:
            for call in calls:
                call.closed.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 1)

    async def test_late_lookup_cannot_change_generic_session(self):
        ws = FakeWebSocket()
        live = FakeLive()
        connector = RecordingConnector(live)
        call = await self.prepare_call(ws)
        call.lookup_complete.clear()
        await live.incoming.put(
            {"type": "session.started", "session": {"delegation": {"type": "client"}}}
        )
        with patch("surecall_gateway.media._LOOKUP_WAIT", 0.01):
            task = asyncio.create_task(LiveMediaRelay(connector)(ws, call))
            try:
                self.assertEqual(
                    (await asyncio.wait_for(live.outgoing.get(), 1))["type"],
                    "session.input_audio.append",
                )
                call.greeting_outcome = "matched"
                call.greeting_name = "Late Caller"
                call.lookup_complete.set()
                await asyncio.sleep(0.03)
                self.assertEqual(connector.greetings, [None])
            finally:
                call.closed.set()
                await asyncio.wait_for(task, 1)

    async def test_disconnect_cancels_pending_personalized_startup(self):
        ws = FakeWebSocket()
        live = FakeLive()
        call = await self.prepare_call(ws, "Ann")
        await live.incoming.put(
            {"type": "session.started", "session": {"delegation": {"type": "client"}}}
        )
        task = asyncio.create_task(LiveMediaRelay(RecordingConnector(live))(ws, call))
        await asyncio.wait_for(live.outgoing.get(), 1)
        call.closed.set()
        await asyncio.wait_for(task, 1)
        self.assertTrue(ws.outgoing.empty())

    async def test_personalized_startup_overflow_fails_instead_of_dropping_input(self):
        ws = FakeWebSocket()
        live = FakeLive()
        call = await self.prepare_call(ws, "Ann")
        await live.incoming.put(
            {"type": "session.started", "session": {"delegation": {"type": "client"}}}
        )
        task = asyncio.create_task(LiveMediaRelay(RecordingConnector(live))(ws, call))
        await asyncio.wait_for(live.outgoing.get(), 1)
        audio = base64.b64encode(b"\x01\x00" * 480).decode()
        for _ in range(751):
            await ws.incoming.put(json.dumps({"kind": "AudioData", "audioData": {"data": audio}}))
        with self.assertRaisesRegex(RuntimeError, "Input audio queue overflow"):
            await asyncio.wait_for(task, 1)
        self.assertTrue(ws.outgoing.empty())

    async def test_startup_audio_backlog_is_forwarded_without_overflow(self):
        ws = FakeWebSocket()
        live = FakeLive()
        relay = LiveMediaRelay(FakeConnector(live))
        call = Call("handle", "event", b"context", 0)
        await ws.incoming.put(
            json.dumps(
                {
                    "kind": "AudioMetadata",
                    "audioMetadata": {
                        "encoding": "PCM",
                        "sampleRate": 24000,
                        "channels": 1,
                        "length": 960,
                    },
                }
            )
        )
        audio = b"\x01\x00" * 480
        frame = json.dumps(
            {"kind": "AudioData", "audioData": {"data": base64.b64encode(audio).decode()}}
        )
        for _ in range(50):
            await ws.incoming.put(json.dumps({"kind": "AudioData", "audioData": {"silent": True}}))
        for _ in range(80):
            await ws.incoming.put(frame)
        task = asyncio.create_task(relay(ws, call))
        await asyncio.sleep(0.05)
        await live.incoming.put(
            {"type": "session.started", "session": {"delegation": {"type": "client"}}}
        )
        next_audio = b"\x02\x00" * 480
        next_frame = json.dumps(
            {"kind": "AudioData", "audioData": {"data": base64.b64encode(next_audio).decode()}}
        )

        async def send_new_audio():
            for _ in range(15):
                await asyncio.sleep(0.02)
                await ws.incoming.put(next_frame)

        producer = asyncio.create_task(send_new_audio())
        try:
            started = asyncio.get_running_loop().time()
            for expected in [audio] * 80 + [next_audio] * 15:
                sent = await asyncio.wait_for(live.outgoing.get(), timeout=1)
                self.assertEqual(base64.b64decode(sent["audio"]), expected)
            self.assertGreaterEqual(asyncio.get_running_loop().time() - started, 1.3)
            self.assertFalse(task.done())
        finally:
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
            call.closed.set()
            await asyncio.wait_for(task, timeout=1)

    async def test_input_overflow_ends_session_instead_of_dropping_audio(self):
        ws = FakeWebSocket()
        live = FakeLive()
        relay = LiveMediaRelay(FakeConnector(live))
        await ws.incoming.put(
            json.dumps(
                {
                    "kind": "AudioMetadata",
                    "audioMetadata": {
                        "encoding": "PCM",
                        "sampleRate": 24000,
                        "channels": 1,
                        "length": 960,
                    },
                }
            )
        )
        audio = base64.b64encode(b"\x01\x00" * 480).decode()
        for _ in range(760):
            await ws.incoming.put(json.dumps({"kind": "AudioData", "audioData": {"data": audio}}))
        await live.incoming.put(
            {"type": "session.started", "session": {"delegation": {"type": "client"}}}
        )
        with self.assertRaisesRegex(RuntimeError, "Input audio queue overflow"):
            await asyncio.wait_for(relay(ws, Call("handle", "event", b"context", 0)), timeout=1)

    async def test_call_closure_cancels_pending_live_startup(self):
        ws = FakeWebSocket()
        live = FakeLive()
        call = Call("handle", "event", b"context", 0)
        await ws.incoming.put(
            json.dumps(
                {
                    "kind": "AudioMetadata",
                    "audioMetadata": {
                        "encoding": "PCM",
                        "sampleRate": 24000,
                        "channels": 1,
                        "length": 960,
                    },
                }
            )
        )
        task = asyncio.create_task(LiveMediaRelay(FakeConnector(live))(ws, call))
        await asyncio.sleep(0)
        call.closed.set()
        await asyncio.wait_for(task, timeout=1)

    async def test_interruption_unblocks_a_future_scheduled_frame(self):
        websocket = FakeWebSocket()
        playback = Playback(websocket)
        player = asyncio.create_task(playback.run())
        try:
            playback.append(bytes(960), 0, 20)
            playback.append(bytes(960), 5000, 5020)
            await asyncio.wait_for(websocket.outgoing.get(), timeout=1)
            await asyncio.sleep(0.03)
            await playback.interrupt()
            self.assertEqual(
                (await asyncio.wait_for(websocket.outgoing.get(), 1))["Kind"], "StopAudio"
            )
            playback.append(bytes(960), 5020, 5040)
            self.assertEqual(
                (await asyncio.wait_for(websocket.outgoing.get(), 1))["Kind"], "AudioData"
            )
        finally:
            player.cancel()
            await asyncio.gather(player, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
