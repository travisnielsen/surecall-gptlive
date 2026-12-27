import asyncio
import unittest
from dataclasses import replace

from surecall_gateway.observation_dispatch import ObservationDispatcher
from surecall_gateway.observation_fence import ObservationFence
from surecall_gateway.semantic import ObservationResult, SemanticObservation
from surecall_gateway.transcript import TranscriptAssembler
from surecall_gateway.transcript_observer import ObservationRevision
from tests.test_gateway_observation_dispatch import source
from tests.test_gateway_semantic import observation


class ObservationFenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.routine = []
        self.hazards = []
        self.failures = []
        self.stale = []
        self.fence = ObservationFence(
            "call-1",
            ObservationRevision(1, 2, 3),
            on_observation=lambda candidate, result: self.routine.append(result),
            on_hazard=lambda candidate, result: self.hazards.append(result),
            on_unavailable=lambda candidate, value: self.failures.append(value),
            on_stale=lambda candidate, value: self.stale.append((candidate, value)),
        )
        self.candidate = TranscriptAssembler().feed({"delta": "Smoke", "start_ms": 0, "end_ms": 1})[
            0
        ]
        self.input = source(self.candidate)

    def result(self, value=None, **changes):
        return ObservationResult(
            value or self.input, SemanticObservation.model_validate(observation(**changes))
        )

    async def test_stale_routine_requests_clarification_but_hazard_survives_revision_change(self):
        await self.fence.advance(ObservationRevision(1, 2, 3), 3, 4)
        await self.fence.observed(self.candidate, self.result())
        await self.fence.observed(
            self.candidate, self.result(safety="danger", safety_evidence="Smoke")
        )
        self.assertFalse(self.routine)
        self.assertEqual(len(self.hazards), 1)
        self.assertEqual(self.stale, [(self.candidate, self.input)])

    async def test_partial_hazard_takes_precedence_over_unavailable_routine_fields(self):
        await self.fence.observed(self.candidate, ObservationResult(self.input, None, "Smoke"))
        self.assertEqual(len(self.hazards), 1)
        self.assertFalse(self.routine)
        self.assertFalse(self.failures)

    async def test_wrong_call_generation_and_closed_call_never_receive_results(self):
        await self.fence.observed(
            self.candidate, self.result(replace(self.input, call_id="other"), safety="danger")
        )
        await self.fence.observed(
            self.candidate, self.result(replace(self.input, generation=2), safety="danger")
        )
        await self.fence.close()
        await self.fence.observed(self.candidate, self.result(safety="danger"))
        await self.fence.unavailable(self.candidate, self.input)
        self.assertFalse(self.hazards)
        self.assertFalse(self.failures)
        self.assertFalse(self.stale)

    async def test_current_routine_and_stale_failures_are_reported(self):
        await self.fence.observed(self.candidate, self.result())
        await self.fence.advance(ObservationRevision(1, 2, 3), 3, 4)
        await self.fence.unavailable(self.candidate, self.input)
        self.assertEqual(len(self.routine), 1)
        self.assertEqual(len(self.failures), 1)
        with self.assertRaises(ValueError):
            await self.fence.advance(ObservationRevision(1, 3, 4), 2, 4)

    async def test_hazard_state_and_revision_are_applied_before_late_routine(self):
        state = {"hazard": False}
        routine = []

        def latch_hazard(candidate, result):
            state["hazard"] = True
            return ObservationRevision(1, 3, 3)

        fence = ObservationFence(
            "call-1",
            ObservationRevision(1, 2, 3),
            on_observation=lambda candidate, result: routine.append(result),
            on_hazard=latch_hazard,
            on_unavailable=lambda candidate, value: None,
            on_stale=lambda candidate, value: None,
        )
        await fence.observed(self.candidate, self.result(safety="danger", safety_evidence="Smoke"))
        await fence.observed(self.candidate, self.result())
        self.assertTrue(state["hazard"])
        self.assertEqual(fence.revision(), ObservationRevision(1, 3, 3))
        self.assertFalse(routine)

    async def test_state_transition_rejects_stale_and_closed_before_applying(self):
        changes = []
        await self.fence.transition(
            ObservationRevision(1, 2, 3), 3, 4, lambda: changes.append("applied")
        )
        with self.assertRaises(ValueError):
            await self.fence.transition(
                ObservationRevision(1, 2, 3), 4, 5, lambda: changes.append("stale")
            )
        with self.assertRaises(ValueError):
            await self.fence.transition(
                ObservationRevision(1, 3, 4), 3, 4, lambda: changes.append("replayed")
            )
        await self.fence.close()
        with self.assertRaises(RuntimeError):
            await self.fence.transition(
                ObservationRevision(1, 3, 4), 4, 4, lambda: changes.append("closed")
            )
        self.assertEqual(changes, ["applied"])

    async def test_later_hazard_preempts_earlier_slow_routine_result(self):
        release_routine = asyncio.Event()
        hazard_seen = asyncio.Event()
        routine_processed = asyncio.Event()
        routine = []
        stale = []

        class Interpreter:
            async def interpret(self, value):
                if value.utterance == "Routine":
                    await release_routine.wait()
                    data = observation()
                else:
                    data = observation(safety="danger", safety_evidence="Smoke")
                return ObservationResult(value, SemanticObservation.model_validate(data))

        def latch(candidate, result):
            hazard_seen.set()
            return ObservationRevision(1, 3, 3)

        fence = ObservationFence(
            "call-1",
            ObservationRevision(1, 2, 3),
            on_observation=lambda candidate, result: routine.append(result),
            on_hazard=latch,
            on_unavailable=lambda candidate, value: None,
            on_stale=lambda candidate, value: stale.append(value),
        )

        class TrackingSink:
            async def observed(self, candidate, result):
                await fence.observed(candidate, result)
                if candidate.text == "Routine":
                    routine_processed.set()

            async def unavailable(self, candidate, value):
                await fence.unavailable(candidate, value)

        dispatcher = ObservationDispatcher(Interpreter(), TrackingSink())
        assembler = TranscriptAssembler()
        assembler.feed({"delta": "Routine", "start_ms": 0, "end_ms": 1})
        first = assembler.flush()
        assembler.feed({"delta": "Smoke", "start_ms": 2, "end_ms": 3})
        second = assembler.flush()
        dispatcher.submit(first, source(first))
        dispatcher.submit(second, source(second))
        task = asyncio.create_task(dispatcher.run())
        try:
            await asyncio.wait_for(hazard_seen.wait(), 1)
            release_routine.set()
            await asyncio.wait_for(routine_processed.wait(), 1)
            self.assertFalse(routine)
            self.assertEqual(len(stale), 1)
            self.assertEqual(fence.revision(), ObservationRevision(1, 3, 3))
        finally:
            release_routine.set()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
