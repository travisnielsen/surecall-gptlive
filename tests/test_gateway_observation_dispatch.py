import asyncio
import unittest
from dataclasses import replace

from surecall_gateway.observation_dispatch import ObservationDispatcher, ObservationQueueFull
from surecall_gateway.semantic import (
    ObservationInput,
    ObservationResult,
    SemanticFailureReason,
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
        self.failure = SemanticInferenceError("synthetic failure")

    async def interpret(self, value):
        self.inputs.append(value)
        self.started.set()
        await self.release.wait()
        if self.fail:
            raise self.failure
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
    async def test_checkpoint_context_changes_keep_newest_batch_cache_and_share_pending(self):
        releases = {name: asyncio.Event() for name in ("address", "close")}
        started = asyncio.Queue()

        class BatchInterpreter(Interpreter):
            async def interpret_batch(self, sources):
                self.inputs.append(sources)
                checkpoint = sources[0].checkpoint
                started.put_nowait(checkpoint)
                await releases[checkpoint].wait()
                return tuple(ObservationResult(
                    item, SemanticObservation.model_validate(observation()),
                ) for item in sources)

        client = BatchInterpreter()
        dispatcher = ObservationDispatcher(client, Sink())
        candidate = TranscriptAssembler().feed(
            {"delta": "No", "start_ms": 0, "end_ms": 10},
        )[0]
        old = (replace(source(candidate), checkpoint="address"),)
        new = (replace(source(candidate), checkpoint="close"),)
        older = asyncio.create_task(dispatcher.request_batch(old))
        newer = None
        shared = None
        try:
            self.assertEqual(await asyncio.wait_for(started.get(), 1), "address")
            newer = asyncio.create_task(dispatcher.request_batch(new))
            self.assertEqual(await asyncio.wait_for(started.get(), 1), "close")
            shared = asyncio.create_task(dispatcher.request_batch(new))
            await asyncio.sleep(0)
            releases["close"].set()
            expected = await newer
            self.assertEqual(await shared, expected)
            releases["address"].set()
            await older
            self.assertEqual(await dispatcher.request_batch(new), expected)
            self.assertEqual(len(client.inputs), 2)
            self.assertEqual(dispatcher.routine_attempts, 2)
            self.assertEqual(dispatcher.reused, 2)
        finally:
            for task in (older, newer, shared):
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    async def test_older_completion_cannot_evict_newer_result_before_final(self):
        releases = {text: asyncio.Event() for text in ("No", "No, nobody")}
        started, completed = asyncio.Queue(), asyncio.Queue()
        inputs = []

        class ReversedInterpreter:
            async def interpret(self, value):
                inputs.append(value)
                started.put_nowait(value.utterance)
                await releases[value.utterance].wait()
                completed.put_nowait(value.utterance)
                return ObservationResult(value, SemanticObservation.model_validate(observation()))

        sink = Sink()
        dispatcher = ObservationDispatcher(ReversedInterpreter(), sink)
        assembler = TranscriptAssembler()
        first = assembler.feed({"delta": "No", "start_ms": 0, "end_ms": 10})[0]
        dispatcher.submit(first, source(first))
        task = asyncio.create_task(dispatcher.run())
        try:
            self.assertEqual(await asyncio.wait_for(started.get(), 1), "No")
            second = assembler.feed({"delta": ", nobody", "start_ms": 10, "end_ms": 20})[0]
            dispatcher.submit(second, source(second))
            self.assertEqual(await asyncio.wait_for(started.get(), 1), "No, nobody")
            for text in ("No, nobody", "No"):
                releases[text].set()
                self.assertEqual(await asyncio.wait_for(completed.get(), 1), text)
            final = assembler.flush()
            dispatcher.submit(final, source(final))
            candidate, result = await asyncio.wait_for(sink.results.get(), 1)
            self.assertTrue(candidate.final)
            self.assertEqual(result.source, source(final))
            self.assertEqual(len(inputs), 2)
            self.assertEqual(dispatcher.reused, 1)
            self.assertEqual(dispatcher.final_deliveries, 1)
            self.assertTrue(sink.results.empty())
            self.assertFalse(dispatcher._results)
            self.assertFalse(dispatcher._latest_sources)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_changed_question_or_revision_cannot_reuse_partial(self):
        for changes in (
            {"checkpoint": "sms"},
            {"question_sequence": 200},
            {"workflow_revision": 4},
            {"issue_revision": 4},
        ):
            with self.subTest(changes=changes):
                model, sink = Interpreter(), Sink()
                model.release.set()
                dispatcher = ObservationDispatcher(model, sink)
                assembler = TranscriptAssembler()
                partial = assembler.feed({"delta": "No", "start_ms": 0, "end_ms": 10})[0]
                original = replace(source(partial), checkpoint="safety", question_sequence=100)
                dispatcher.submit(partial, original)
                task = asyncio.create_task(dispatcher.run())
                try:
                    await asyncio.wait_for(model.started.wait(), 1)
                    await asyncio.sleep(0)
                    final = assembler.flush()
                    dispatcher.submit(final, replace(original, **changes))
                    await asyncio.wait_for(sink.results.get(), 1)
                    self.assertEqual(len(model.inputs), 2)
                    self.assertEqual(dispatcher.reused, 0)
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

    async def test_attached_final_leaves_second_worker_available_for_hazard(self):
        started, release = asyncio.Event(), asyncio.Event()

        class ConcurrentInterpreter:
            async def interpret(self, value):
                if value.utterance == "Routine":
                    started.set()
                    await release.wait()
                    fields = observation()
                else:
                    fields = observation(safety="danger", safety_evidence="Smoke")
                return ObservationResult(value, SemanticObservation.model_validate(fields))

        sink = Sink()
        dispatcher = ObservationDispatcher(ConcurrentInterpreter(), sink)
        assembler = TranscriptAssembler()
        partial = assembler.feed({"delta": "Routine", "start_ms": 0, "end_ms": 10})[0]
        dispatcher.submit(partial, source(partial))
        task = asyncio.create_task(dispatcher.run())
        try:
            await asyncio.wait_for(started.wait(), 1)
            final = assembler.flush()
            dispatcher.submit(final, source(final))
            hazard = assembler.feed({"delta": "Smoke", "start_ms": 20, "end_ms": 30})[0]
            dispatcher.submit(hazard, source(hazard))
            candidate, result = await asyncio.wait_for(sink.results.get(), 1)
            self.assertEqual(candidate.text, "Smoke")
            self.assertEqual(result.observation.safety, "danger")
            self.assertFalse(release.is_set())
            release.set()
            candidate, _ = await asyncio.wait_for(sink.results.get(), 1)
            self.assertTrue(candidate.final)
            self.assertEqual(dispatcher.attempts, 2)
        finally:
            release.set()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_identical_failed_partial_and_final_share_one_explicit_failure(self):
        model, sink = Interpreter(), Sink()
        model.fail = True
        dispatcher = ObservationDispatcher(model, sink)
        assembler = TranscriptAssembler()
        partial = assembler.feed({"delta": "No", "start_ms": 0, "end_ms": 10})[0]
        dispatcher.submit(partial, source(partial))
        task = asyncio.create_task(dispatcher.run())
        try:
            await asyncio.wait_for(model.started.wait(), 1)
            final = assembler.flush()
            dispatcher.submit(final, source(final))
            model.release.set()
            failed, _ = await asyncio.wait_for(sink.errors.get(), 1)
            self.assertTrue(failed.final)
            self.assertTrue(sink.errors.empty())
            self.assertEqual(dispatcher.attempts, 1)
            self.assertEqual(dispatcher.failed, 1)
            self.assertTrue(sink.results.empty())
            self.assertFalse(dispatcher._results)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_completed_partial_is_reused_but_changed_final_is_not(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                model, sink = Interpreter(), Sink()
                model.release.set()
                dispatcher = ObservationDispatcher(model, sink)
                assembler = TranscriptAssembler()
                partial = assembler.feed({"delta": "No", "start_ms": 0, "end_ms": 10})[0]
                dispatcher.submit(partial, source(partial))
                task = asyncio.create_task(dispatcher.run())
                try:
                    await asyncio.wait_for(model.started.wait(), 1)
                    await asyncio.sleep(0)
                    if changed:
                        assembler.feed({"delta": ", actually yes", "start_ms": 10, "end_ms": 20})
                    final = assembler.flush()
                    dispatcher.submit(final, source(final))
                    candidate, result = await asyncio.wait_for(sink.results.get(), 1)
                    self.assertTrue(candidate.final)
                    self.assertEqual(result.source, source(final))
                    self.assertEqual(len(model.inputs), 2 if changed else 1)
                    self.assertEqual(dispatcher.reused, 0 if changed else 1)
                    self.assertFalse(dispatcher._results)
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

    async def test_same_words_in_distinct_episodes_are_not_reused(self):
        model, sink = Interpreter(), Sink()
        model.release.set()
        dispatcher = ObservationDispatcher(model, sink)
        assembler = TranscriptAssembler()
        task = asyncio.create_task(dispatcher.run())
        try:
            for index in range(2):
                assembler.feed({"delta": "No", "start_ms": index * 100, "end_ms": index * 100 + 10})
                final = assembler.flush()
                dispatcher.submit(final, source(final))
                await asyncio.wait_for(sink.results.get(), 1)
            self.assertEqual(len(model.inputs), 2)
            self.assertEqual(dispatcher.reused, 0)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_identical_inflight_partial_and_final_share_inference(self):
        model, sink = Interpreter(), Sink()
        dispatcher = ObservationDispatcher(model, sink)
        assembler = TranscriptAssembler()
        partial = assembler.feed({"delta": "No", "start_ms": 0, "end_ms": 10})[0]
        dispatcher.submit(partial, source(partial))
        task = asyncio.create_task(dispatcher.run())
        try:
            await asyncio.wait_for(model.started.wait(), 1)
            final = assembler.flush()
            dispatcher.submit(final, source(final))
            await asyncio.sleep(0)
            model.release.set()
            candidate, result = await asyncio.wait_for(sink.results.get(), 1)
            self.assertTrue(candidate.final)
            self.assertEqual(result.source, source(final))
            self.assertEqual(len(model.inputs), 1)
            self.assertTrue(sink.results.empty())
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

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
        model.failure = SemanticInferenceError(
            "sensitive caller transcript", reason=SemanticFailureReason.QUESTION_PROVENANCE,
        )
        model.release.set()
        dispatcher = ObservationDispatcher(model, sink)
        assembler = TranscriptAssembler()
        candidate = assembler.feed({"delta": "Hello", "start_ms": 0, "end_ms": 1})[0]
        value = replace(source(candidate), purpose="policy")
        dispatcher.submit(candidate, value)
        task = None
        try:
            with self.assertLogs("surecall_gateway.observation_dispatch", level="WARNING") as logs:
                task = asyncio.create_task(dispatcher.run())
                failed = await asyncio.wait_for(sink.errors.get(), 1)
            self.assertEqual(failed[1], value)
            self.assertTrue(sink.results.empty())
            logged = "\n".join(logs.output)
            self.assertIn("call=call-1", logged)
            self.assertIn(f"turn={candidate.turn_id}", logged)
            self.assertIn("purpose=policy", logged)
            self.assertIn("reason=question_provenance", logged)
            self.assertNotIn("sensitive caller transcript", logged)
        finally:
            if task is not None:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def test_batch_failure_logs_reason_and_preserves_the_error(self):
        error = SemanticInferenceError(
            "sensitive batch transcript", reason=SemanticFailureReason.COVERAGE,
        )

        class BatchInterpreter(Interpreter):
            async def interpret_batch(self, sources):
                raise error

        dispatcher = ObservationDispatcher(BatchInterpreter(), Sink())
        candidate = TranscriptAssembler().feed(
            {"delta": "Status", "start_ms": 0, "end_ms": 10},
        )[0]
        with (
            self.assertLogs("surecall_gateway.observation_dispatch", level="WARNING") as logs,
            self.assertRaises(SemanticInferenceError) as raised,
        ):
            await dispatcher.request_batch((source(candidate),))
        self.assertIs(raised.exception, error)
        logged = "\n".join(logs.output)
        self.assertIn("reason=coverage", logged)
        self.assertIn(f"turns={candidate.turn_id}", logged)
        self.assertNotIn("sensitive batch transcript", logged)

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
