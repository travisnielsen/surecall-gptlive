import asyncio
import base64
import json
import unittest
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

from surecall_gateway.calls import Call
from surecall_gateway.media import (
    FoundryLiveConnector,
    LiveMediaRelay,
    Playback,
    _acs_audio,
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


class GatewayMediaTests(unittest.IsolatedAsyncioTestCase):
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
            self.assertGreaterEqual(asyncio.get_running_loop().time() - started, 1.7)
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
        for _ in range(260):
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
