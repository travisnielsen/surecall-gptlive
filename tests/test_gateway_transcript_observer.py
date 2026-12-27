import asyncio
import unittest

from surecall_gateway.transcript_observer import LiveTranscriptObserver, ObservationRevision
from tests.test_gateway_observation_dispatch import Interpreter, Sink


class TranscriptObserverTests(unittest.IsolatedAsyncioTestCase):
    async def test_external_boundary_flag_does_not_establish_a_trusted_turn(self):
        model, sink = Interpreter(), Sink()
        observer = LiveTranscriptObserver(
            "call-1", model, sink, lambda: ObservationRevision(1, 0, 0), settle_seconds=0.01
        )
        task = asyncio.create_task(observer.run())
        try:
            observer.feed(
                {"delta": "No", "start_ms": 0, "end_ms": 10, "boundary_trusted": True}
            )
            await asyncio.wait_for(model.started.wait(), 1)
            await asyncio.sleep(0.03)
            model.release.set()
            candidate, _ = await asyncio.wait_for(sink.results.get(), 1)
            self.assertTrue(candidate.final)
            self.assertTrue(candidate.boundary_inferred)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await observer.close()

    async def test_partial_and_idle_flush_use_original_turn_revision(self):
        model, sink = Interpreter(), Sink()
        revision = ObservationRevision(1, 2, 3)
        observer = LiveTranscriptObserver(
            "call-1", model, sink, lambda: revision, settle_seconds=0.01
        )
        task = asyncio.create_task(observer.run())
        try:
            observer.feed({"delta": "Smoke", "start_ms": 0, "end_ms": 10})
            await asyncio.wait_for(model.started.wait(), 1)
            revision = ObservationRevision(1, 4, 5)
            observer.feed({"delta": " in the elevator", "start_ms": 10, "end_ms": 20})
            await asyncio.sleep(0.03)
            model.release.set()
            final = await asyncio.wait_for(sink.results.get(), 1)
            self.assertTrue(final[0].final)
            self.assertEqual(final[0].text, "Smoke in the elevator")
            self.assertTrue(final[0].boundary_inferred)
            self.assertEqual(final[1].source.workflow_revision, 2)
            self.assertEqual(final[1].source.issue_revision, 3)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await observer.close()

    async def test_cancellation_stops_inflight_inference(self):
        model, sink = Interpreter(), Sink()
        observer = LiveTranscriptObserver(
            "call-1", model, sink, lambda: ObservationRevision(1, 0, 0)
        )
        task = asyncio.create_task(observer.run())
        observer.feed({"delta": "Smoke", "start_ms": 0, "end_ms": 10})
        await asyncio.wait_for(model.started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await observer.close()
        self.assertTrue(sink.results.empty())

    async def test_each_turn_keeps_its_original_question_context(self):
        model, sink = Interpreter(), Sink()
        context = "safety"
        observer = LiveTranscriptObserver(
            "call-1",
            model,
            sink,
            lambda: ObservationRevision(1, 0, 0),
            expected_answer=lambda: context,
            settle_seconds=0.01,
        )
        task = asyncio.create_task(observer.run())
        try:
            observer.feed({"delta": "No", "start_ms": 0, "end_ms": 10})
            await asyncio.wait_for(model.started.wait(), 1)
            context = "sms"
            observer.feed({"delta": ", nobody", "start_ms": 10, "end_ms": 20})
            await asyncio.sleep(0.03)
            model.release.set()
            candidate, result = await asyncio.wait_for(sink.results.get(), 1)
            self.assertTrue(candidate.final)
            self.assertEqual(result.source.expected_answer, "safety")
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await observer.close()
