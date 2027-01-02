import asyncio
import sys
import unittest
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from azure.core.exceptions import HttpResponseError

from gateway.calls import Call
from gateway.recording import log_recording_files, record_state, start_call_recording

_SCRIPTS = Path(__file__).resolve().parents[1] / ".github/skills/call-analysis/scripts"


def connected_call() -> Call:
    call = Call("handle", "event", b"context", 0, connection_id="connection-1")
    call.connected.set()
    return call


class RecordingTests(unittest.IsolatedAsyncioTestCase):
    async def test_recording_is_requested_only_after_the_call_connects(self):
        acs = AsyncMock()
        acs.start_recording.return_value = ("recording-1", True)
        call = Call("handle", "event", b"context", 0, connection_id="connection-1")
        task = asyncio.create_task(
            start_call_recording(acs, call, callback_base="https://gateway")
        )
        await asyncio.sleep(0)
        acs.start_recording.assert_not_awaited()
        call.connected.set()
        await asyncio.wait_for(task, 1)
        acs.start_recording.assert_awaited_once()

    async def test_waits_until_acs_reports_the_recording_active(self):
        acs = AsyncMock()
        acs.start_recording.return_value = ("recording-1", False)
        call = connected_call()
        with self.assertLogs("gateway", "INFO") as logs:
            task = asyncio.create_task(
                start_call_recording(acs, call, callback_base="https://gateway")
            )
            await asyncio.sleep(0)
            record_state(call, {"state": "inactive"})
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            record_state(call, {"state": "active"})
            await asyncio.wait_for(task, 1)
        acs.start_recording.assert_awaited_once_with(
            "connection-1", "https://gateway/callbacks/handle"
        )
        self.assertIn("Recording active", logs.output[-1])

    async def test_failure_or_timeout_does_not_end_the_call(self):
        async def hang(*_):
            await asyncio.Event().wait()

        for outcome, expected in (
            (HttpResponseError("refused"), "Recording failed"),
            (hang, "not confirmed active"),
        ):
            acs = AsyncMock()
            acs.start_recording.side_effect = outcome
            with self.assertLogs("gateway", "WARNING") as logs:
                await start_call_recording(
                    acs, connected_call(), callback_base="https://gateway", timeout=0.01
                )
            self.assertIn(expected, logs.output[-1])

    async def test_logged_lines_are_found_by_the_download_script(self):
        acs = AsyncMock()
        acs.start_recording.return_value = ("recording-1", True)
        call = connected_call()
        event = {
            "subject": "/recording/call/c/serverCallId/s/recordingId/recording-1",
            "data": {
                "recordingDurationMs": 1000,
                "recordingStorageInfo": {
                    "recordingChunks": [
                        {
                            "index": 0,
                            "contentLocation": "https://a.asm.skype.com/content",
                            "metadataLocation": "https://a.asm.skype.com/metadata\nforged",
                        }
                    ]
                },
            },
        }
        with self.assertLogs("gateway", "INFO") as logs:
            await start_call_recording(acs, call, callback_base="https://gateway")
            log_recording_files(event)
        with patch("sys.path", [str(_SCRIPTS), *sys.path]):
            select = run_path(str(_SCRIPTS / "download_recording.py"))["select_files"]
        messages = [record.getMessage() for record in reversed(logs.records)]
        self.assertEqual(
            select(messages, call.diagnostic_id),
            ("recording-1", {0: ("https://a.asm.skype.com/content", "unknown")}),
        )
        with self.assertRaises(SystemExit):
            select(messages, "0" * 16)

    async def test_download_reads_the_sdk_response(self):
        class Response:  # like the SDK's: not iterable itself
            async def iter_bytes(self):
                yield b"au"
                yield b"dio"

        client = AsyncMock()
        client.__aenter__.return_value = client
        client.download_recording.return_value = Response()
        with patch("sys.path", [str(_SCRIPTS), *sys.path]):
            download = run_path(str(_SCRIPTS / "download_recording.py"))["download"]
        replacements = {
            "CallAutomationClient": lambda **_: client,
            "AzureCliCredential": AsyncMock,
            "_endpoint": lambda: "https://example.invalid",
        }
        with patch.dict(download.__globals__, replacements), TemporaryDirectory() as folder:
            await download({0: ("content-url", "metadata-url")}, Path(folder))
            self.assertEqual((Path(folder) / "recording-0.wav").read_bytes(), b"audio")
