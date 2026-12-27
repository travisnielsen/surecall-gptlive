import asyncio
import unittest
from unittest.mock import AsyncMock

from surecall_gateway.call_control import CallControlState, ControlState
from surecall_gateway.calls import Call


class CallControlStateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.call = Call("handle", "event", b"context", 0, connection_id="provider-call")
        self.control = CallControlState(self.call)

    async def test_transfer_announces_before_submit_and_correlates_callback(self):
        events = []

        async def announce():
            events.append("announcement")

        async def submit(connection, operation):
            events.append("submit")
            self.assertFalse(
                await self.control.transfer_event("other-call", operation, accepted=True)
            )
            self.assertFalse(
                await self.control.transfer_event(connection, "other-operation", accepted=True)
            )
            self.assertTrue(await self.control.transfer_event(connection, operation, accepted=True))

        outcome = await self.control.transfer(announce, submit, timeout=1)
        self.assertEqual(events, ["announcement", "submit"])
        self.assertEqual(outcome, ControlState.TRANSFER_ACCEPTED)
        with self.assertRaises(ValueError):
            await self.control.hang_up(AsyncMock(), timeout=1)

    async def test_failed_transfer_allows_one_hangup(self):
        async def submit(connection, operation):
            await self.control.transfer_event(connection, operation, accepted=False)

        outcome = await self.control.transfer(AsyncMock(), submit, timeout=1)
        self.assertEqual(outcome, ControlState.TRANSFER_FAILED)
        hang_up = AsyncMock()
        await self.control.hang_up(hang_up, timeout=1)
        hang_up.assert_awaited_once_with("provider-call")
        with self.assertRaises(ValueError):
            await self.control.hang_up(hang_up, timeout=1)

    async def test_unknown_transfer_cannot_hang_up_and_late_callback_is_honored(self):
        captured = []

        async def submit(connection, operation):
            captured.append((connection, operation))

        outcome = await self.control.transfer(AsyncMock(), submit, timeout=0.01)
        self.assertEqual(outcome, ControlState.TRANSFER_UNKNOWN)
        with self.assertRaises(ValueError):
            await self.control.hang_up(AsyncMock(), timeout=1)
        self.assertTrue(await self.control.transfer_event(*captured[0], accepted=True))
        self.assertEqual(self.control.state, ControlState.TRANSFER_ACCEPTED)

    async def test_announcement_failure_prevents_transfer_submission(self):
        submit = AsyncMock()
        announce = AsyncMock(side_effect=RuntimeError("announcement unavailable"))
        with self.assertRaises(RuntimeError):
            await self.control.transfer(announce, submit, timeout=1)
        submit.assert_not_awaited()
        self.assertEqual(self.control.state, ControlState.TRANSFER_FAILED)

    async def test_timed_out_submit_is_unknown_and_never_blindly_retried(self):
        async def submit(connection, operation):
            await asyncio.Event().wait()

        with self.assertRaises(TimeoutError):
            await self.control.transfer(AsyncMock(), submit, timeout=0.01)
        self.assertEqual(self.control.state, ControlState.TRANSFER_UNKNOWN)
        with self.assertRaises(ValueError):
            await self.control.transfer(AsyncMock(), submit, timeout=1)
        with self.assertRaises(ValueError):
            await self.control.hang_up(AsyncMock(), timeout=1)

    async def test_cancelled_callback_wait_is_unknown_until_a_late_result(self):
        submitted = asyncio.Event()
        captured = []

        async def submit(connection, operation):
            captured.append((connection, operation))
            submitted.set()

        task = asyncio.create_task(self.control.transfer(AsyncMock(), submit, timeout=1))
        await asyncio.wait_for(submitted.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.control.state, ControlState.TRANSFER_UNKNOWN)
        self.assertTrue(await self.control.transfer_event(*captured[0], accepted=False))
        self.assertEqual(self.control.state, ControlState.TRANSFER_FAILED)

    async def test_timed_out_hangup_is_not_retried(self):
        async def hang_up(connection):
            await asyncio.Event().wait()

        with self.assertRaises(TimeoutError):
            await self.control.hang_up(hang_up, timeout=0.01)
        self.assertEqual(self.control.state, ControlState.HANGUP_UNKNOWN)
        with self.assertRaises(ValueError):
            await self.control.hang_up(hang_up, timeout=1)

    async def test_hangup_rechecks_authorization_before_submission(self):
        submit = AsyncMock()
        with self.assertRaises(ValueError):
            await self.control.hang_up(submit, timeout=1, allowed=lambda: False)
        submit.assert_not_awaited()
        self.assertEqual(self.control.state, ControlState.READY)
