import asyncio
import unittest
from dataclasses import replace

from gateway.call_observer import CallerObservation, ObservationResult
from gateway.observation_fence import ObservationRevision
from gateway.observation_state import ObservationDisposition, ObservationState
from gateway.transcript import TranscriptAssembler
from tests.support import source
from tests.test_gateway_call_observer import observation


class ObservationStateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = ObservationState("call-1", 1)
        self.assembler = TranscriptAssembler()

    def turn(self, text):
        self.assembler.feed({"delta": text, "start_ms": 0, "end_ms": 1})
        candidate = self.assembler.flush()
        return replace(candidate, boundary_inferred=False)

    async def observe(self, candidate, **fields):
        value = replace(source(candidate), workflow_revision=0, issue_revision=0)
        result = ObservationResult(value, CallerObservation.model_validate(observation(**fields)))
        await self.state.observed(candidate, result)
        return result

    async def advance(self, state, revision, workflow_revision, issue_revision):
        await state.transition(revision, workflow_revision, issue_revision, lambda: None)

    async def test_preserves_multiple_facts_without_retaining_transcript_or_authorizing(self):
        candidate = self.turn("100 Wacker in Chicago, broken elevator light")
        with self.assertLogs("gateway.observation_state", level="DEBUG") as logs:
            await self.observe(
                candidate,
                street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                street_name=[{"state": "provided", "value": "Wacker", "evidence": "Wacker"}],
                city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                issue_description="broken elevator light",
            )
        logged = "\n".join(logs.output)
        self.assertIn("Observation accepted: call=call-1", logged)
        self.assertIn("topic=relevant", logged)
        self.assertIn("off_topic_streak=0", logged)
        for private in ("Wacker", "Chicago", "broken elevator light"):
            self.assertNotIn(private, logged)
        turn = self.state.turns[0]
        self.assertEqual(turn.observation.intent, "new_issue")
        self.assertEqual(turn.observation.city[0].value, "Chicago")
        self.assertEqual(turn.observation.issue_description, "broken elevator light")
        self.assertFalse(hasattr(turn, "text"))
        turn.observation.city.clear()
        self.assertEqual(len(self.state.turns[0].observation.city), 1)
        self.assertEqual(self.state.disposition, ObservationDisposition.CONTINUE)

    async def test_turn_retains_context_and_original_revisions_without_implying_speech(self):
        candidate = self.turn("no")
        value = replace(
            source(candidate),
            workflow_revision=0,
            issue_revision=0,
            expected_answer="safety",
        )
        result = ObservationResult(value, CallerObservation.model_validate(observation()))
        await self.state.observed(candidate, result)
        turn = self.state.turns[0]
        self.assertEqual(turn.revision, ObservationRevision(1, 0, 0))
        self.assertEqual(turn.expected_answer, "safety")

    async def test_off_topic_streak_follows_observer_count_and_latches_close(self):
        for step, count in enumerate((1, 2, 0, 1, 2)):
            await self.observe(
                self.turn(f"turn-{step}"), topic="off_topic",
                consecutive_off_topic_turns=count,
            )
            self.assertEqual(self.state.off_topic_streak, count)
        self.assertEqual(self.state.disposition, ObservationDisposition.CONTINUE)
        await self.observe(self.turn("third"), topic="off_topic", consecutive_off_topic_turns=3)
        self.assertEqual(self.state.disposition, ObservationDisposition.CLOSE_OFF_TOPIC)
        await self.observe(self.turn("status"), topic="relevant")
        self.assertEqual(self.state.disposition, ObservationDisposition.CLOSE_OFF_TOPIC)

    async def test_hazard_preempts_close_and_suppresses_late_routine(self):
        for text in ("joke", "capital"):
            await self.observe(
                self.turn(text), topic="off_topic", consecutive_off_topic_turns=2
            )
        candidate = self.turn("Smoke")
        partial = replace(candidate, final=False)
        result = await self.observe(partial, safety="danger", safety_evidence="Smoke")
        self.assertEqual(self.state.disposition, ObservationDisposition.ESCALATE)
        self.assertEqual(self.state.revision(), ObservationRevision(1, 1, 0))
        await self.state.observed(candidate, result)
        await self.observe(self.turn("ordinary"), topic="relevant")
        self.assertEqual(len(self.state.turns), 2)
        self.assertEqual(self.state.disposition, ObservationDisposition.ESCALATE)

    async def test_stale_or_failed_observation_requires_clarification(self):
        stale = self.turn("address")
        result = ObservationResult(
            replace(source(stale), workflow_revision=0, issue_revision=0),
            CallerObservation.model_validate(observation()),
        )
        await self.advance(self.state, ObservationRevision(1, 0, 0), 1, 0)
        await self.state.observed(stale, result)
        self.assertFalse(self.state.turns)
        self.assertEqual(self.state.disposition, ObservationDisposition.CLARIFY)

        other = ObservationState("call-1", 1)
        candidate = self.turn("request")
        value = replace(source(candidate), workflow_revision=0, issue_revision=0)
        await other.unavailable(candidate, value)
        self.assertEqual(other.disposition, ObservationDisposition.CLARIFY)
        await other.observed(
            candidate, ObservationResult(value, CallerObservation.model_validate(observation()))
        )
        self.assertEqual(other.disposition, ObservationDisposition.CONTINUE)
        await other.unavailable(replace(candidate, final=False), value)
        self.assertEqual(other.disposition, ObservationDisposition.CONTINUE)

    async def test_partial_and_replayed_turns_do_not_consume_off_topic_budget(self):
        candidate = self.turn("joke")
        partial = replace(candidate, final=False)
        await self.observe(partial, topic="off_topic", consecutive_off_topic_turns=1)
        self.assertEqual(self.state.off_topic_streak, 0)
        result = await self.observe(candidate, topic="off_topic", consecutive_off_topic_turns=1)
        await self.state.observed(candidate, result)
        self.assertEqual(self.state.off_topic_streak, 1)
        self.assertEqual(len(self.state.turns), 1)

    async def test_unavailable_or_stale_turn_breaks_off_topic_streak(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                state = ObservationState("call-1", 1)
                first = self.turn(f"joke-{stale}")
                first_source = replace(source(first), workflow_revision=0, issue_revision=0)
                result = ObservationResult(
                    first_source, CallerObservation.model_validate(observation(topic="off_topic"))
                )
                await state.observed(first, result)
                candidate = self.turn(f"unclassified-{stale}")
                candidate_source = replace(source(candidate), workflow_revision=0, issue_revision=0)
                if stale:
                    await self.advance(state, state.revision(), 1, 0)
                    result = ObservationResult(
                        candidate_source,
                        CallerObservation.model_validate(observation(topic="off_topic")),
                    )
                    await state.observed(candidate, result)
                else:
                    await state.unavailable(candidate, candidate_source)
                self.assertEqual(state.off_topic_streak, 0)
                self.assertEqual(state.disposition, ObservationDisposition.CLARIFY)
                await state.close()

    async def test_native_recovery_requires_complete_current_caller_evidence(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                state = ObservationState("call-1", 1)
                self.assembler = TranscriptAssembler()
                failed = self.turn("unclassified native evidence")
                failed_source = replace(
                    source(failed), workflow_revision=0, issue_revision=0,
                )
                value = CallerObservation.model_validate(observation(
                    intent=None, issue_description=None, consecutive_off_topic_turns=0,
                ))
                if stale:
                    await self.advance(state, state.revision(), 1, 0)
                    await state.observed(failed, ObservationResult(failed_source, value))
                else:
                    await state.unavailable(failed, failed_source)
                other = self.turn("unrelated fresh evidence")
                other_source = replace(
                    source(other), workflow_revision=state.revision().workflow_revision,
                    issue_revision=0,
                )
                await state.observed(other, ObservationResult(other_source, value))
                self.assertEqual(state.disposition, ObservationDisposition.CLARIFY)
                combined = replace(
                    self.turn("unclassified native evidence clarified"),
                    event_ids=(*failed.event_ids, *other.event_ids),
                )
                combined_source = replace(
                    source(combined), workflow_revision=state.revision().workflow_revision,
                    issue_revision=0,
                )
                await state.observed(combined, ObservationResult(combined_source, value))
                self.assertFalse(state.pending_clarifications)
                self.assertEqual(state.disposition, ObservationDisposition.CONTINUE)
                await state.unavailable(failed, failed_source)
                self.assertEqual(state.disposition, ObservationDisposition.CONTINUE)
                await state.close()

    async def test_waiters_observe_changes_and_close_without_losing_notifications(self):
        version = self.state.change_number
        waiters = [asyncio.create_task(self.state.wait_for_change(version)) for _ in range(2)]
        await asyncio.sleep(0)
        await self.observe(self.turn("a request"))
        changes = await asyncio.gather(*waiters)
        self.assertEqual(changes, [version + 1, version + 1])
        self.assertEqual(await self.state.wait_for_change(version), version + 1)

        pending = asyncio.create_task(self.state.wait_for_change(self.state.change_number))
        await asyncio.sleep(0)
        await self.state.close()
        self.assertEqual(await pending, version + 2)
        with self.assertRaises(RuntimeError):
            await self.state.wait_for_change(self.state.change_number)
        with self.assertRaises(ValueError):
            await self.state.wait_for_change(self.state.change_number + 1)

    async def test_cross_call_and_cleanup_never_accept_results(self):
        candidate = self.turn("address")
        value = replace(source(candidate), call_id="other", workflow_revision=0, issue_revision=0)
        result = ObservationResult(value, CallerObservation.model_validate(observation()))
        await self.state.observed(candidate, result)
        self.assertFalse(self.state.turns)
        await self.observe(self.turn("request"))
        await self.state.close()
        self.assertFalse(self.state.turns)
        self.assertEqual(self.state.disposition, ObservationDisposition.CLOSED)
        await self.state.observed(candidate, result)
        self.assertFalse(self.state.turns)

    async def test_capacity_and_mismatched_provenance_fail_explicitly(self):
        state = ObservationState("call-1", 1, max_turns=1)
        first = self.turn("first")
        first_source = replace(source(first), workflow_revision=0, issue_revision=0)
        result = ObservationResult(first_source, CallerObservation.model_validate(observation()))
        await state.observed(first, result)
        second = self.turn("second")
        second_source = replace(source(second), workflow_revision=0, issue_revision=0)
        with self.assertRaisesRegex(ValueError, "provenance"):
            await state.unavailable(second, first_source)
        with self.assertRaisesRegex(RuntimeError, "turn limit"):
            await state.unavailable(second, second_source)
