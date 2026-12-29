import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from surecall_gateway.observation_dispatch import ObservationDispatcher
from surecall_gateway.semantic import ObservationContext, ObservationResult, SemanticObservation
from surecall_gateway.transcript_observer import LiveTranscriptObserver, ObservationRevision
from tests.test_gateway_observation_dispatch import Interpreter, Sink
from tests.test_gateway_semantic import observation


class TranscriptObserverTests(unittest.IsolatedAsyncioTestCase):
    async def test_controlled_checkpoints_use_newest_input_then_stable_final_reuse(self):
        waits = asyncio.Queue()
        clock = SimpleNamespace(now=0.0)

        async def controlled_wait(awaitable, *, timeout):
            action = asyncio.get_running_loop().create_future()
            waits.put_nowait((clock.now + timeout, action))
            try:
                if await action:
                    raise TimeoutError
                return await awaitable
            finally:
                awaitable.close()

        class HazardInterpreter:
            def __init__(self):
                self.inputs = []

            async def interpret(self, value):
                self.inputs.append(value)
                return ObservationResult(
                    value,
                    SemanticObservation.model_validate(
                        observation(safety="danger", safety_evidence="Smoke")
                    ),
                )

        model, sink = HazardInterpreter(), Sink()
        observer = LiveTranscriptObserver(
            "call-1", model, sink, lambda: ObservationRevision(1, 0, 0)
        )
        with (
            patch(
                "surecall_gateway.transcript_observer.time",
                SimpleNamespace(monotonic=lambda: clock.now),
            ),
            patch(
                "surecall_gateway.transcript_observer.asyncio",
                SimpleNamespace(TaskGroup=asyncio.TaskGroup, wait_for=controlled_wait),
            ),
        ):
            task = asyncio.create_task(observer.run())
            try:
                observer.feed({"delta": "Smoke", "start_ms": 0, "end_ms": 100})
                deadline, action = await asyncio.wait_for(waits.get(), 1)
                self.assertEqual(deadline, 0.75)
                for when, text in ((0.5, " in"), (0.99, " hall")):
                    clock.now = when
                    observer.feed(
                        {
                            "delta": text,
                            "start_ms": int(when * 1000),
                            "end_ms": int(when * 1000) + 1,
                        }
                    )
                    action.set_result(False)
                    deadline, action = await asyncio.wait_for(waits.get(), 1)
                    self.assertEqual(deadline, 1.0)
                clock.now = deadline
                action.set_result(True)
                candidate, _ = await asyncio.wait_for(sink.results.get(), 1)
                self.assertFalse(candidate.final)
                self.assertEqual(model.inputs[-1].utterance, "Smoke in hall")
                deadline, action = await asyncio.wait_for(waits.get(), 1)
                self.assertAlmostEqual(deadline, 1.74)
                for when, text in ((1.5, " more"), (1.99, " now")):
                    clock.now = when
                    observer.feed(
                        {
                            "delta": text,
                            "start_ms": int(when * 1000),
                            "end_ms": int(when * 1000) + 1,
                        }
                    )
                    action.set_result(False)
                    deadline, action = await asyncio.wait_for(waits.get(), 1)
                    self.assertEqual(deadline, 2.0)
                clock.now = deadline
                action.set_result(True)
                candidate, _ = await asyncio.wait_for(sink.results.get(), 1)
                self.assertFalse(candidate.final)
                self.assertEqual(model.inputs[-1].utterance, "Smoke in hall more now")
                deadline, action = await asyncio.wait_for(waits.get(), 1)
                self.assertAlmostEqual(deadline, clock.now + 0.74)
                clock.now = deadline
                action.set_result(True)
                candidate, result = await asyncio.wait_for(sink.results.get(), 1)
                self.assertTrue(candidate.final)
                self.assertEqual(candidate.text, "Smoke in hall more now")
                self.assertEqual(result.source, model.inputs[-1])
                self.assertEqual(len(model.inputs), 2)
                self.assertEqual(observer._dispatcher.reused, 1)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await observer.close()

    async def test_stage_and_question_identity_are_captured_before_delayed_dispatch(self):
        model, sink = Interpreter(), Sink()
        model.release.set()
        context = ObservationContext("safety", 100)
        observer = LiveTranscriptObserver(
            "call-1",
            model,
            sink,
            lambda: ObservationRevision(1, 2, 3),
            context=lambda: context,
            settle_seconds=0.01,
        )
        task = asyncio.create_task(observer.run())
        try:
            observer.feed({"delta": "No", "start_ms": 110, "end_ms": 120})
            context = ObservationContext("sms", 200)
            _, result = await asyncio.wait_for(sink.results.get(), 1)
            self.assertEqual(result.source.checkpoint, "safety")
            self.assertEqual(result.source.question_sequence, 100)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await observer.close()

    async def test_reconstructed_fragment_replay_reduces_all_requests(self):
        class LegacyDispatcher(ObservationDispatcher):
            async def _interpret(self, source):
                return await self._interpreter.interpret(source)

        class LegacyObserver(LiveTranscriptObserver):
            def _submit(self, candidate):
                super()._submit(candidate)
                if not candidate.final:
                    self._dispatcher.submit(candidate, self._latest[1])

        episodes = (
            ("intent", "I need", " to report an issue."),
            ("address", "Sure. The address", " is 100 Wacker Drive in Chicago."),
            ("description", "There is a broken", " light on elevator number 3."),
            ("safety", "N", "o"),
            ("review", "N", "o"),
            ("sms", "N", "o"),
            ("order", "Thank", " you."),
            ("close", "No, thank you.", " Goodbye."),
        )
        counts, finals = [], []
        context = [ObservationContext()]
        for observer_type in (LegacyObserver, LiveTranscriptObserver):
            model, sink = Interpreter(), Sink()
            model.release.set()
            observer = observer_type(
                "call-1",
                model,
                sink,
                lambda: ObservationRevision(1, 2, 3),
                context=lambda: context[0],
            )
            if observer_type is LegacyObserver:
                observer._dispatcher = LegacyDispatcher(model, sink)
            task = asyncio.create_task(observer.run())
            delivered = []
            try:
                for index, (stage, first, second) in enumerate(episodes):
                    context[0] = ObservationContext(stage, index)
                    start = index * 2000
                    observer.feed({"delta": first, "start_ms": start, "end_ms": start + 100})
                    await asyncio.sleep(0.05)
                    observer.feed({"delta": second, "start_ms": start + 100, "end_ms": start + 200})
                    final, result = await asyncio.wait_for(sink.results.get(), 2)
                    delivered.append((final.text, result.source.checkpoint, result.observation))
                counts.append(len(model.inputs))
                finals.append(delivered)
                self.assertTrue(sink.errors.empty())
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await observer.close()
        self.assertEqual(counts[0], 24)
        self.assertLessEqual(counts[1], 12)
        self.assertEqual(counts[1], 8)
        self.assertEqual(finals[0], finals[1])

    async def test_continuous_speech_gets_a_one_second_partial_hazard_check(self):
        class HazardInterpreter:
            def __init__(self):
                self.inputs = []
                self.started_at = None

            async def interpret(self, value):
                self.started_at = asyncio.get_running_loop().time()
                self.inputs.append(value)
                return ObservationResult(
                    value,
                    SemanticObservation.model_validate(
                        observation(safety="danger", safety_evidence="Smoke")
                    ),
                )

        model, sink = HazardInterpreter(), Sink()
        observer = LiveTranscriptObserver(
            "call-1", model, sink, lambda: ObservationRevision(1, 0, 0)
        )
        task = asyncio.create_task(observer.run())
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            for index in range(11):
                observer.feed(
                    {
                        "delta": "Smoke" if index == 0 else " in",
                        "start_ms": index * 100,
                        "end_ms": (index + 1) * 100,
                    }
                )
                await asyncio.sleep(0.1)
            candidate, _ = await asyncio.wait_for(sink.results.get(), 0.5)
            self.assertFalse(candidate.final)
            self.assertGreaterEqual(model.started_at - started, 1.0)
            self.assertLess(model.started_at - started, 1.4)
            self.assertEqual(len(model.inputs), 1)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await observer.close()

    async def test_fragment_burst_waits_for_stability_and_calls_once(self):
        model, sink = Interpreter(), Sink()
        model.release.set()
        observer = LiveTranscriptObserver(
            "call-1", model, sink, lambda: ObservationRevision(1, 0, 0), settle_seconds=0.02
        )
        task = asyncio.create_task(observer.run())
        try:
            for index, text in enumerate(("Sure.", " The", " address", " is 100 Oak")):
                observer.feed({"delta": text, "start_ms": index * 10, "end_ms": (index + 1) * 10})
                await asyncio.sleep(0)
            self.assertEqual(model.inputs, [])
            candidate, _ = await asyncio.wait_for(sink.results.get(), 1)
            self.assertTrue(candidate.final)
            self.assertEqual(candidate.text, "Sure. The address is 100 Oak")
            self.assertEqual(len(model.inputs), 1)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await observer.close()

    async def test_external_boundary_flag_does_not_establish_a_trusted_turn(self):
        model, sink = Interpreter(), Sink()
        observer = LiveTranscriptObserver(
            "call-1", model, sink, lambda: ObservationRevision(1, 0, 0), settle_seconds=0.01
        )
        task = asyncio.create_task(observer.run())
        try:
            observer.feed({"delta": "No", "start_ms": 0, "end_ms": 10, "boundary_trusted": True})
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
            revision = ObservationRevision(1, 4, 5)
            observer.feed({"delta": " in the elevator", "start_ms": 10, "end_ms": 20})
            await asyncio.wait_for(model.started.wait(), 1)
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
            context = "sms"
            observer.feed({"delta": ", nobody", "start_ms": 10, "end_ms": 20})
            await asyncio.wait_for(model.started.wait(), 1)
            await asyncio.sleep(0.03)
            model.release.set()
            candidate, result = await asyncio.wait_for(sink.results.get(), 1)
            self.assertTrue(candidate.final)
            self.assertEqual(result.source.expected_answer, "safety")
            self.assertEqual(candidate.text, "No, nobody")
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await observer.close()
