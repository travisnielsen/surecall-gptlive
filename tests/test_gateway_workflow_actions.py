import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from websockets.exceptions import ConnectionClosed

from surecall_gateway.call_control import CallControlState, ControlState
from surecall_gateway.calls import Call
from surecall_gateway.live_directives import Directive
from surecall_gateway.media import Playback, PlaybackInterrupted
from surecall_gateway.observation_state import ObservationDisposition
from surecall_gateway.workflow import WorkflowPhase
from surecall_gateway.workflow_actions import WorkflowActions
from surecall_gateway.workflow_runtime import WorkflowRuntime
from tests.test_gateway_semantic import observation
from tests.test_gateway_workflow_runtime import FixtureInterpreter


class WorkflowActionsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.call = Call("handle", "event", b"context", 0, connection_id="provider-call")
        self.call.control = CallControlState(self.call)
        self.provider = SimpleNamespace(hang_up=AsyncMock(), submit_transfer=AsyncMock())
        self.snapshot = SimpleNamespace(
            phase=WorkflowPhase.INTAKE, disposition=ObservationDisposition.ESCALATE
        )
        self.runtime = SimpleNamespace(
            workflow=SimpleNamespace(snapshot=self.snapshot),
            announce_transfer=AsyncMock(),
            announce_terminal=AsyncMock(),
            terminal_is_current=lambda _: True,
        )
        self.actions = WorkflowActions(
            self.call,
            self.provider,
            "+12045550100",
            None,
            announcement_timeout=0.01,
            provider_timeout=0.05,
        )
        self.actions.runtime = self.runtime

    async def test_hazard_submits_transfer_after_announcement_and_honors_acceptance(self):
        events = []

        async def announce(*args, **kwargs):
            events.append("announcement")

        async def submit(connection, target, operation):
            events.append("transfer")
            await self.call.control.transfer_event(connection, operation, accepted=True)

        self.runtime.announce_transfer.side_effect = announce
        self.provider.submit_transfer.side_effect = submit
        await self.actions.hazard(self.snapshot)
        self.assertEqual(events, ["announcement", "transfer"])
        self.assertEqual(self.call.control.state, ControlState.TRANSFER_ACCEPTED)
        self.provider.hang_up.assert_not_awaited()

    async def test_unconfirmed_announcement_does_not_prevent_emergency_transfer(self):
        self.runtime.announce_transfer.side_effect = TimeoutError()

        async def submit(connection, target, operation):
            await self.call.control.transfer_event(connection, operation, accepted=True)

        self.provider.submit_transfer.side_effect = submit
        await self.actions.hazard(self.snapshot)
        self.provider.submit_transfer.assert_awaited_once()
        self.provider.hang_up.assert_not_awaited()

    async def test_announcement_runtime_failure_does_not_prevent_emergency_transfer(self):
        self.runtime.announce_transfer.side_effect = RuntimeError("announcement unavailable")

        async def submit(connection, target, operation):
            await self.call.control.transfer_event(connection, operation, accepted=True)

        self.provider.submit_transfer.side_effect = submit
        await self.actions.hazard(self.snapshot)
        self.provider.submit_transfer.assert_awaited_once()
        self.provider.hang_up.assert_not_awaited()

    async def test_closed_live_connection_does_not_prevent_emergency_transfer(self):
        self.runtime.announce_transfer.side_effect = ConnectionClosed(None, None)

        async def submit(connection, target, operation):
            await self.call.control.transfer_event(connection, operation, accepted=True)

        self.provider.submit_transfer.side_effect = submit
        await self.actions.hazard(self.snapshot)
        self.provider.submit_transfer.assert_awaited_once()
        self.assertEqual(self.call.control.state, ControlState.TRANSFER_ACCEPTED)

    async def test_transport_error_does_not_prevent_emergency_transfer(self):
        self.runtime.announce_transfer.side_effect = OSError("connection lost")

        async def submit(connection, target, operation):
            await self.call.control.transfer_event(connection, operation, accepted=True)

        self.provider.submit_transfer.side_effect = submit
        await self.actions.hazard(self.snapshot)
        self.provider.submit_transfer.assert_awaited_once()
        self.assertEqual(self.call.control.state, ControlState.TRANSFER_ACCEPTED)

    async def test_cancelled_transfer_does_not_submit_after_call_closes(self):
        started = asyncio.Event()

        async def announce(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        self.runtime.announce_transfer.side_effect = announce
        transfer = asyncio.create_task(self.actions.hazard(self.snapshot))
        await started.wait()
        self.call.closed.set()
        transfer.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await transfer
        self.provider.submit_transfer.assert_not_awaited()

    async def test_cancellation_does_not_duplicate_inflight_transfer(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def submit(connection, target, operation):
            started.set()
            await release.wait()
            await self.call.control.transfer_event(connection, operation, accepted=True)

        self.provider.submit_transfer.side_effect = submit
        transfer = asyncio.create_task(self.actions.hazard(self.snapshot))
        await started.wait()
        transfer.cancel()
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await transfer
        self.provider.submit_transfer.assert_awaited_once()
        self.assertEqual(self.call.control.state, ControlState.TRANSFER_ACCEPTED)

    async def test_failed_transfer_announces_failure_before_hangup(self):
        async def submit(connection, target, operation):
            await self.call.control.transfer_event(connection, operation, accepted=False)

        self.provider.submit_transfer.side_effect = submit
        await self.actions.hazard(self.snapshot)
        self.runtime.announce_terminal.assert_awaited_once_with(
            Directive.TRANSFER_FAILURE, self.snapshot, timeout=0.03
        )
        self.provider.hang_up.assert_awaited_once_with("provider-call")

    async def test_hazard_during_failure_guidance_retries_the_guidance(self):
        requested = SimpleNamespace(
            phase=WorkflowPhase.TRANSFERRING, disposition=ObservationDisposition.CONTINUE
        )
        hazard = SimpleNamespace(
            phase=WorkflowPhase.TRANSFERRING, disposition=ObservationDisposition.ESCALATE
        )
        self.runtime.workflow.snapshot = requested

        async def submit(connection, target, operation):
            await self.call.control.transfer_event(connection, operation, accepted=False)

        async def announce(*args, **kwargs):
            self.runtime.workflow.snapshot = hazard

        self.provider.submit_transfer.side_effect = submit

        async def terminal(*args, **kwargs):
            if self.runtime.announce_terminal.await_count == 1:
                await announce()

        self.runtime.announce_terminal.side_effect = terminal
        await self.actions.requested_transfer(requested)
        self.assertEqual(self.runtime.announce_terminal.await_count, 2)
        self.provider.hang_up.assert_awaited_once()

    async def test_failed_transfer_waits_for_pending_observation_before_hangup(self):
        requested = SimpleNamespace(
            phase=WorkflowPhase.TRANSFERRING,
            disposition=ObservationDisposition.CONTINUE,
            change_number=0,
        )
        pending = SimpleNamespace(
            phase=WorkflowPhase.TRANSFERRING,
            disposition=ObservationDisposition.OBSERVING,
            change_number=1,
        )
        hazard = SimpleNamespace(
            phase=WorkflowPhase.TRANSFERRING,
            disposition=ObservationDisposition.ESCALATE,
            change_number=2,
        )
        self.runtime.workflow.snapshot = requested
        entered, release = asyncio.Event(), asyncio.Event()

        async def submit(connection, target, operation):
            self.runtime.workflow.snapshot = pending
            await self.call.control.transfer_event(connection, operation, accepted=False)

        async def wait_for_change(_):
            entered.set()
            await release.wait()
            self.runtime.workflow.snapshot = hazard

        self.runtime.observer = SimpleNamespace(
            state=SimpleNamespace(wait_for_change=wait_for_change)
        )
        self.provider.submit_transfer.side_effect = submit
        task = asyncio.create_task(self.actions.requested_transfer(requested))
        await asyncio.wait_for(entered.wait(), 1)
        self.provider.hang_up.assert_not_awaited()
        release.set()
        await task
        self.runtime.announce_terminal.assert_awaited_once_with(
            Directive.TRANSFER_FAILURE, hazard, timeout=0.03
        )
        self.provider.hang_up.assert_awaited_once()

    async def test_unknown_transfer_never_hangs_up(self):
        await self.actions.hazard(self.snapshot)
        self.assertEqual(self.call.control.state, ControlState.TRANSFER_UNKNOWN)
        self.provider.hang_up.assert_not_awaited()

    async def test_requested_transfer_is_submitted_without_latching_a_hazard(self):
        self.snapshot = SimpleNamespace(
            phase=WorkflowPhase.TRANSFERRING, disposition=ObservationDisposition.CONTINUE
        )
        self.runtime.workflow.snapshot = self.snapshot
        context = SimpleNamespace(latch_hazard=AsyncMock())
        self.actions._context = context

        async def submit(connection, target, operation):
            await self.call.control.transfer_event(connection, operation, accepted=True)

        self.provider.submit_transfer.side_effect = submit
        await self.actions.requested_transfer(self.snapshot)
        context.latch_hazard.assert_not_awaited()
        self.assertEqual(self.call.control.state, ControlState.TRANSFER_ACCEPTED)
        self.provider.hang_up.assert_not_awaited()

    async def test_hazard_during_requested_transfer_does_not_cancel_submission(self):
        requested = SimpleNamespace(
            phase=WorkflowPhase.TRANSFERRING, disposition=ObservationDisposition.CONTINUE
        )
        hazard = SimpleNamespace(
            phase=WorkflowPhase.TRANSFERRING, disposition=ObservationDisposition.ESCALATE
        )
        self.runtime.workflow.snapshot = requested
        entered, release = asyncio.Event(), asyncio.Event()

        async def announce(*args, **kwargs):
            entered.set()
            await release.wait()

        async def submit(connection, target, operation):
            await self.call.control.transfer_event(connection, operation, accepted=True)

        self.runtime.announce_transfer.side_effect = announce
        self.provider.submit_transfer.side_effect = submit
        requested_task = asyncio.create_task(self.actions.requested_transfer(requested))
        await asyncio.wait_for(entered.wait(), 1)
        self.runtime.workflow.snapshot = hazard
        await self.actions.hazard(hazard)
        release.set()
        await requested_task
        self.provider.submit_transfer.assert_awaited_once()
        self.provider.hang_up.assert_not_awaited()

    async def test_safety_fallback_submits_once_when_hazard_interrupts_announcement(self):
        events = asyncio.Queue()
        submitted = asyncio.Event()

        async def send(event, guard):
            if not guard():
                return False
            events.put_nowait(event)
            return True

        async def submit(connection, target, operation):
            await self.call.control.transfer_event(connection, operation, accepted=True)
            submitted.set()

        self.provider.submit_transfer.side_effect = submit
        self.actions._announcement_timeout = 0.1
        self.actions._provider_timeout = 0.2
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Broken light": observation(
                        intent="new_issue", issue_description="Broken light"
                    ),
                    "Smoke": observation(
                        issue_description=None, safety="danger", safety_evidence="Smoke"
                    ),
                }
            ),
            send,
            on_hazard=self.actions.hazard,
            on_off_topic_close=self.actions.off_topic,
            on_requested_transfer=self.actions.requested_transfer,
            settle_seconds=0.01,
            safety_fallback_seconds=0.05,
        )
        self.actions.runtime = runtime
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(events.get(), 1)
            runtime.feed({"delta": "Broken light", "start_ms": 100, "end_ms": 110})
            await asyncio.wait_for(events.get(), 1)
            announcement = await asyncio.wait_for(events.get(), 1)
            self.assertIn("transfer you to a live agent", announcement["content"])
            runtime.feed({"delta": "Smoke", "start_ms": 2000, "end_ms": 2010})
            await asyncio.wait_for(submitted.wait(), 1)
            self.assertEqual(self.call.control.state, ControlState.TRANSFER_ACCEPTED)
            self.provider.submit_transfer.assert_awaited_once()
            self.provider.hang_up.assert_not_awaited()
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await runtime.close()

    async def test_safety_fallback_transfers_when_directive_send_stalls(self):
        lock = asyncio.Lock()
        started = asyncio.Event()
        release = asyncio.Event()
        submitted = asyncio.Event()

        async def send(event, guard):
            async with lock:
                if not guard():
                    return False
                if "Before we continue" in event["content"]:
                    started.set()
                    await release.wait()
                return True

        async def submit(connection, target, operation):
            await self.call.control.transfer_event(connection, operation, accepted=True)
            submitted.set()

        self.provider.submit_transfer.side_effect = submit
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Broken light": observation(
                        intent="new_issue", issue_description="Broken light"
                    )
                }
            ),
            send,
            on_hazard=self.actions.hazard,
            on_off_topic_close=self.actions.off_topic,
            on_requested_transfer=self.actions.requested_transfer,
            settle_seconds=0.01,
            safety_fallback_seconds=0.05,
        )
        self.actions.runtime = runtime
        task = asyncio.create_task(runtime.run())
        try:
            runtime.feed({"delta": "Broken light", "start_ms": 100, "end_ms": 110})
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.wait_for(submitted.wait(), 1)
            self.provider.submit_transfer.assert_awaited_once()
            self.provider.hang_up.assert_not_awaited()
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await runtime.close()

    async def test_new_hazard_preempts_normal_goodbye_hangup(self):
        self.snapshot = SimpleNamespace(
            phase=WorkflowPhase.FINISHING, disposition=ObservationDisposition.CONTINUE
        )
        self.runtime.workflow.snapshot = self.snapshot
        entered, release = asyncio.Event(), asyncio.Event()

        async def announce(*args, **kwargs):
            entered.set()
            await release.wait()

        self.runtime.announce_terminal.side_effect = announce
        task = asyncio.create_task(self.actions.normal_close(self.snapshot))
        await asyncio.wait_for(entered.wait(), 1)
        self.runtime.workflow.snapshot = SimpleNamespace(
            phase=WorkflowPhase.FINISHING, disposition=ObservationDisposition.ESCALATE
        )
        release.set()
        await task
        self.provider.hang_up.assert_not_awaited()

    async def test_normal_hangup_waits_for_playback_progress(self):
        self.snapshot = SimpleNamespace(
            phase=WorkflowPhase.FINISHING, disposition=ObservationDisposition.CONTINUE
        )
        self.runtime.workflow.snapshot = self.snapshot
        self.runtime.terminal_end_ms = 200
        entered, release = asyncio.Event(), asyncio.Event()

        async def wait_through(end_ms, *, generation, spoken_after, min_voiced_ms):
            self.assertEqual((end_ms, generation, spoken_after), (200, 1, 0.0))
            entered.set()
            await release.wait()

        playback = SimpleNamespace(generation=1, position=0.0, wait_through=wait_through)
        self.actions._playback = playback
        task = asyncio.create_task(self.actions.normal_close(self.snapshot))
        await asyncio.wait_for(entered.wait(), 1)
        self.provider.hang_up.assert_not_awaited()
        release.set()
        await task
        self.provider.hang_up.assert_awaited_once()

    async def test_normal_hangup_drains_untimed_pcm_without_timeout_fallback(self):
        self.snapshot = SimpleNamespace(
            phase=WorkflowPhase.FINISHING, disposition=ObservationDisposition.CONTINUE,
        )
        self.runtime.workflow.snapshot = self.snapshot
        self.runtime.terminal_end_ms = 100
        websocket = SimpleNamespace(send_json=AsyncMock())
        playback = Playback(websocket)
        actions = WorkflowActions(
            self.call, self.provider, "+12045550100", None, playback=playback,
            announcement_timeout=1, provider_timeout=2,
        )
        actions.runtime = self.runtime
        player = asyncio.create_task(playback.run())
        closing = asyncio.create_task(actions.normal_close(self.snapshot))
        try:
            with self.assertLogs("surecall.gateway", level="DEBUG") as logs:
                playback.append(bytes(4800), None, None)
                async with asyncio.timeout(1):
                    while websocket.send_json.await_count < 5:
                        await asyncio.sleep(0)
                self.provider.hang_up.assert_not_awaited()
                playback.append(bytes(4800), None, None)
                self.assertTrue(await asyncio.wait_for(closing, 2))
            self.provider.hang_up.assert_awaited_once()
            self.assertIn("Terminal playback drain completed", "\n".join(logs.output))
            self.assertFalse(any(record.levelno >= 30 for record in logs.records))
        finally:
            closing.cancel()
            player.cancel()
            await asyncio.gather(closing, player, return_exceptions=True)

    async def test_native_authorization_is_rechecked_after_waiting_for_call_control(self):
        for off_topic in (False, True):
            with self.subTest(off_topic=off_topic):
                self.setUp()
                self.snapshot = SimpleNamespace(
                    phase=WorkflowPhase.FINISHING,
                    disposition=(
                        ObservationDisposition.CLOSE_OFF_TOPIC if off_topic
                        else ObservationDisposition.CONTINUE
                    ),
                )
                self.runtime.workflow.snapshot = self.snapshot
                self.call.control.hang_up = AsyncMock(wraps=self.call.control.hang_up)
                await self.call.control._lock.acquire()
                close = self.actions.off_topic if off_topic else self.actions.normal_close
                task = asyncio.create_task(close(self.snapshot))
                try:
                    async with asyncio.timeout(1):
                        while self.call.control.hang_up.await_count == 0:
                            await asyncio.sleep(0)
                    self.runtime.terminal_is_current = lambda _: False
                finally:
                    self.call.control._lock.release()
                self.assertFalse(await asyncio.wait_for(task, 1))
                self.provider.hang_up.assert_not_awaited()
                self.assertEqual(self.call.control.state, ControlState.READY)

    async def test_terminal_transport_failure_does_not_prevent_hangup(self):
        for error in (ConnectionClosed(None, None), OSError("connection lost")):
            for off_topic in (False, True):
                with self.subTest(error=type(error).__name__, off_topic=off_topic):
                    self.call.control = CallControlState(self.call)
                    self.actions._control = self.call.control
                    self.provider.hang_up.reset_mock()
                    self.snapshot = SimpleNamespace(
                        phase=WorkflowPhase.FINISHING,
                        disposition=(
                            ObservationDisposition.CLOSE_OFF_TOPIC
                            if off_topic
                            else ObservationDisposition.CONTINUE
                        ),
                    )
                    self.runtime.workflow.snapshot = self.snapshot
                    self.runtime.announce_terminal.side_effect = error
                    if off_topic:
                        result = await self.actions.off_topic(self.snapshot)
                    else:
                        result = await self.actions.normal_close(self.snapshot)
                    self.assertTrue(result)
                    self.provider.hang_up.assert_awaited_once()

    async def test_terminal_transport_failure_does_not_override_hazard(self):
        self.snapshot = SimpleNamespace(
            phase=WorkflowPhase.FINISHING, disposition=ObservationDisposition.CONTINUE
        )
        self.runtime.workflow.snapshot = self.snapshot

        async def fail_after_hazard(*args, **kwargs):
            self.runtime.workflow.snapshot = SimpleNamespace(
                phase=WorkflowPhase.FINISHING, disposition=ObservationDisposition.ESCALATE
            )
            raise ConnectionClosed(None, None)

        self.runtime.announce_terminal.side_effect = fail_after_hazard
        self.assertFalse(await self.actions.normal_close(self.snapshot))
        self.provider.hang_up.assert_not_awaited()

    async def test_terminal_transport_failure_does_not_hang_up_closed_call(self):
        self.snapshot = SimpleNamespace(
            phase=WorkflowPhase.FINISHING, disposition=ObservationDisposition.CONTINUE
        )
        self.runtime.workflow.snapshot = self.snapshot
        self.runtime.announce_terminal.side_effect = ConnectionClosed(None, None)
        self.call.closed.set()
        self.assertFalse(await self.actions.normal_close(self.snapshot))
        self.provider.hang_up.assert_not_awaited()

    async def test_unconfirmed_goodbye_still_waits_for_its_audio(self):
        self.snapshot = SimpleNamespace(
            phase=WorkflowPhase.FINISHING, disposition=ObservationDisposition.CONTINUE
        )
        self.runtime.workflow.snapshot = self.snapshot
        self.runtime.announce_terminal.side_effect = TimeoutError()
        entered, release = asyncio.Event(), asyncio.Event()

        async def wait_through(end_ms, **kwargs):
            self.assertIsNone(end_ms)
            entered.set()
            await release.wait()

        self.actions._playback = SimpleNamespace(
            generation=1, position=0.0, wait_through=wait_through
        )
        self.actions._announcement_timeout = 1
        task = asyncio.create_task(self.actions.normal_close(self.snapshot))
        await asyncio.wait_for(entered.wait(), 1)
        self.provider.hang_up.assert_not_awaited()
        release.set()
        self.assertTrue(await task)
        self.provider.hang_up.assert_awaited_once()

    async def test_interrupted_goodbye_defers_hangup(self):
        self.snapshot = SimpleNamespace(
            phase=WorkflowPhase.FINISHING, disposition=ObservationDisposition.CONTINUE
        )
        self.runtime.workflow.snapshot = self.snapshot
        self.runtime.terminal_end_ms = 200
        self.actions._playback = SimpleNamespace(
            generation=1, position=0.0,
            wait_through=AsyncMock(side_effect=PlaybackInterrupted()),
        )
        await self.actions.normal_close(self.snapshot)
        self.provider.hang_up.assert_not_awaited()
