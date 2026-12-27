import asyncio
import unittest

from surecall_gateway.observation_dispatch import ObservationDispatcher, ObservationQueueFull
from surecall_gateway.semantic import (
    ObservationInput,
    ObservationResult,
    SemanticInferenceError,
    SemanticObservation,
)
from surecall_gateway.transcript import TranscriptAssembler
from tests.test_gateway_semantic import observation


def source(candidate):
    return ObservationInput(
        call_id="call-1",
        turn_id=candidate.turn_id,
        transcript_event_ids=candidate.event_ids,
        generation=1,
        workflow_revision=2,
        issue_revision=3,
        utterance=candidate.text,
    )


class Interpreter:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.inputs = []
        self.fail = False

    async def interpret(self, value):
        self.inputs.append(value)
        self.started.set()
        await self.release.wait()
        if self.fail:
            raise SemanticInferenceError("synthetic failure")
        return ObservationResult(value, SemanticObservation.model_validate(observation()))


class Sink:
    def __init__(self):
        self.results = asyncio.Queue()
        self.errors = asyncio.Queue()

    async def observed(self, candidate, result):
        await self.results.put((candidate, result))

    async def unavailable(self, candidate, source):
        await self.errors.put((candidate, source))


class ObservationDispatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_final_routine_observations_follow_turn_order(self):
        release_first = asyncio.Event()
        second_finished = asyncio.Event()

        class OrderedInterpreter:
            async def interpret(self, value):
                if value.utterance == "First":
                    await release_first.wait()
                else:
                    second_finished.set()
                return ObservationResult(value, SemanticObservation.model_validate(observation()))

        sink = Sink()
        dispatcher = ObservationDispatcher(OrderedInterpreter(), sink)
        assembler = TranscriptAssembler(gap_ms=0)
        assembler.feed({"delta": "First", "start_ms": 0, "end_ms": 1})
        first = assembler.flush()
        assembler.feed({"delta": "Second", "start_ms": 3, "end_ms": 4})
        second = assembler.flush()
        dispatcher.submit(first, source(first))
        dispatcher.submit(second, source(second))
        task = asyncio.create_task(dispatcher.run())
        try:
            await asyncio.wait_for(second_finished.wait(), 1)
            await asyncio.sleep(0)
            self.assertTrue(sink.results.empty())
            release_first.set()
            results = [await asyncio.wait_for(sink.results.get(), 1) for _ in range(2)]
            self.assertEqual([candidate.text for candidate, _ in results], ["First", "Second"])
        finally:
            release_first.set()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_partial_routine_is_not_delivered_as_final_facts(self):
        model, sink = Interpreter(), Sink()
        model.release.set()
        dispatcher = ObservationDispatcher(model, sink)
        assembler = TranscriptAssembler()
        candidate = assembler.feed({"delta": "Hello", "start_ms": 0, "end_ms": 1})[0]
        dispatcher.submit(candidate, source(candidate))
        task = asyncio.create_task(dispatcher.run())
        try:
            await asyncio.wait_for(model.started.wait(), 1)
            await asyncio.sleep(0)
            self.assertTrue(sink.results.empty())
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_hazard_from_later_final_turn_bypasses_ordered_backlog(self):
        release_first = asyncio.Event()

        class HazardInterpreter:
            async def interpret(self, value):
                if value.utterance == "First":
                    await release_first.wait()
                    result = observation()
                else:
                    result = observation(safety="danger", safety_evidence="Smoke")
                return ObservationResult(value, SemanticObservation.model_validate(result))

        sink = Sink()
        dispatcher = ObservationDispatcher(HazardInterpreter(), sink)
        assembler = TranscriptAssembler()
        assembler.feed({"delta": "First", "start_ms": 0, "end_ms": 1})
        first = assembler.flush()
        assembler.feed({"delta": "Smoke", "start_ms": 2, "end_ms": 3})
        second = assembler.flush()
        dispatcher.submit(first, source(first))
        dispatcher.submit(second, source(second))
        task = asyncio.create_task(dispatcher.run())
        try:
            hazard = await asyncio.wait_for(sink.results.get(), 1)
            self.assertEqual(hazard[0].text, "Smoke")
            self.assertEqual(hazard[1].observation.safety, "danger")
            release_first.set()
            self.assertEqual((await asyncio.wait_for(sink.results.get(), 1))[0].text, "First")
            await asyncio.sleep(0)
            self.assertTrue(sink.results.empty())
        finally:
            release_first.set()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_unprocessed_final_results_have_bounded_backlog(self):
        model, sink = Interpreter(), Sink()
        dispatcher = ObservationDispatcher(model, sink, max_turns=1)
        assembler = TranscriptAssembler()
        assembler.feed({"delta": "First", "start_ms": 0, "end_ms": 1})
        first = assembler.flush()
        assembler.feed({"delta": "Second", "start_ms": 2, "end_ms": 3})
        second = assembler.flush()
        dispatcher.submit(first, source(first))
        task = asyncio.create_task(dispatcher.run())
        try:
            await asyncio.wait_for(model.started.wait(), 1)
            with self.assertRaises(ObservationQueueFull):
                dispatcher.submit(second, source(second))
            model.release.set()
            await asyncio.wait_for(sink.results.get(), 1)
            dispatcher.submit(second, source(second))
            self.assertEqual((await asyncio.wait_for(sink.results.get(), 1))[0].text, "Second")
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_coalesces_pending_fragments_and_delivers_final_result(self):
        model, sink = Interpreter(), Sink()
        dispatcher = ObservationDispatcher(model, sink, max_turns=1)
        assembler = TranscriptAssembler()
        first = assembler.feed({"delta": "Smoke", "start_ms": 0, "end_ms": 100})[0]
        dispatcher.submit(first, source(first))
        task = asyncio.create_task(dispatcher.run())
        try:
            await asyncio.wait_for(model.started.wait(), 1)
            second = assembler.feed({"delta": " in the", "start_ms": 100, "end_ms": 200})[0]
            third = assembler.feed({"delta": " elevator", "start_ms": 200, "end_ms": 300})[0]
            final = assembler.flush()
            for candidate in (second, third, final):
                dispatcher.submit(candidate, source(candidate))
            with self.assertRaises(ValueError):
                dispatcher.submit(third, source(third))
            model.release.set()
            final_result = await asyncio.wait_for(sink.results.get(), 1)
            self.assertTrue(final_result[0].final)
            self.assertEqual(final_result[0].text, "Smoke in the elevator")
            self.assertTrue(sink.results.empty())
            with self.assertRaises(ValueError):
                dispatcher.submit(third, source(third))
            self.assertEqual(final_result[1].source.workflow_revision, 2)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_full_queue_fails_explicitly_without_dropping_another_turn(self):
        model, sink = Interpreter(), Sink()
        dispatcher = ObservationDispatcher(model, sink, max_turns=1)
        assembler = TranscriptAssembler(gap_ms=0)
        first = assembler.feed({"delta": "One", "start_ms": 0, "end_ms": 1})[0]
        dispatcher.submit(first, source(first))
        candidates = assembler.feed({"delta": "Two", "start_ms": 3, "end_ms": 4})
        with self.assertRaises(ObservationQueueFull):
            dispatcher.submit(candidates[-1], source(candidates[-1]))

    async def test_interpreter_failure_is_explicit_and_never_a_result(self):
        model, sink = Interpreter(), Sink()
        model.fail = True
        model.release.set()
        dispatcher = ObservationDispatcher(model, sink)
        assembler = TranscriptAssembler()
        candidate = assembler.feed({"delta": "Hello", "start_ms": 0, "end_ms": 1})[0]
        dispatcher.submit(candidate, source(candidate))
        task = asyncio.create_task(dispatcher.run())
        try:
            failed = await asyncio.wait_for(sink.errors.get(), 1)
            self.assertEqual(failed[1], source(candidate))
            self.assertTrue(sink.results.empty())
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_slow_inference_does_not_block_another_candidate(self):
        slow_started = asyncio.Event()
        release_slow = asyncio.Event()

        class ConcurrentInterpreter:
            async def interpret(self, value):
                if value.utterance == "Routine":
                    slow_started.set()
                    await release_slow.wait()
                    result = observation()
                else:
                    result = observation(safety="danger", safety_evidence="Smoke")
                return ObservationResult(value, SemanticObservation.model_validate(result))

        sink = Sink()
        dispatcher = ObservationDispatcher(ConcurrentInterpreter(), sink)
        assembler = TranscriptAssembler(gap_ms=0)
        first = assembler.feed({"delta": "Routine", "start_ms": 0, "end_ms": 1})[0]
        dispatcher.submit(first, source(first))
        task = asyncio.create_task(dispatcher.run())
        try:
            await asyncio.wait_for(slow_started.wait(), 1)
            candidate = assembler.feed({"delta": "Smoke", "start_ms": 3, "end_ms": 4})[-1]
            dispatcher.submit(candidate, source(candidate))
            result = await asyncio.wait_for(sink.results.get(), 1)
            self.assertEqual(result[0].text, "Smoke")
            self.assertEqual(result[1].observation.safety, "danger")
        finally:
            release_slow.set()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
