import asyncio
import unittest
from dataclasses import replace

from surecall_gateway.observation_state import ObservationDisposition, ObservationState
from surecall_gateway.semantic import ObservationResult, SemanticObservation
from surecall_gateway.transcript import TranscriptAssembler
from surecall_gateway.transcript_observer import ObservationRevision
from tests.test_gateway_observation_dispatch import source
from tests.test_gateway_semantic import observation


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
        result = ObservationResult(value, SemanticObservation.model_validate(observation(**fields)))
        await self.state.observed(candidate, result)
        return result

    async def test_batch_blocks_transitions_and_enriches_without_recounting_policy(self):
        candidates = (self.turn("joke"), self.turn("capital"))
        values = []
        for candidate in candidates:
            value = replace(
                source(candidate), workflow_revision=0, issue_revision=0, purpose="policy",
            )
            result = ObservationResult(value, SemanticObservation.model_validate(
                observation(topic="off_topic"),
            ))
            values.append(result)
            await self.state.observed(candidate, result)
        self.assertEqual(self.state.off_topic_streak, 2)
        self.assertTrue(all(turn.observation.intent is None for turn in self.state.turns))
        self.state.batch_pending(candidates, True)
        for candidate, result in zip(candidates, values, strict=True):
            await self.state.observed(candidate, replace(
                result, source=replace(result.source, purpose="routine"),
            ))
            self.assertEqual(self.state.disposition, ObservationDisposition.OBSERVING)
            with self.assertRaises(ValueError):
                await self.state.advance(self.state.revision(), 1, 0)
        self.state.batch_pending(candidates, False)
        self.assertEqual(self.state.disposition, ObservationDisposition.CONTINUE)
        self.assertEqual(self.state.off_topic_streak, 2)
        self.assertTrue(all(turn.routine for turn in self.state.turns))

    async def test_preserves_multiple_facts_without_retaining_transcript_or_authorizing(self):
        candidate = self.turn("100 Wacker in Chicago, broken elevator light")
        with self.assertLogs("surecall_gateway.observation_state", level="DEBUG") as logs:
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
        result = ObservationResult(value, SemanticObservation.model_validate(observation()))
        await self.state.observed(candidate, result)
        turn = self.state.turns[0]
        self.assertEqual(turn.revision, ObservationRevision(1, 0, 0))
        self.assertEqual(turn.expected_answer, "safety")

    async def test_off_topic_streak_handles_mixed_ambiguous_and_uncertain_turns(self):
        await self.observe(self.turn("joke"), topic="off_topic")
        await self.observe(self.turn("unclear"), topic="ambiguous")
        self.assertEqual(self.state.off_topic_streak, 0)
        await self.observe(self.turn("status and joke"), topic="relevant")
        self.assertEqual(self.state.off_topic_streak, 0)
        await self.observe(self.turn("joke again"), topic="off_topic")
        uncertain = replace(self.turn("uncertain"), uncertain=True)
        await self.observe(uncertain, topic="off_topic")
        self.assertEqual(self.state.off_topic_streak, 0)
        await self.observe(self.turn("another joke"), topic="off_topic")
        await self.observe(self.turn("third joke"), topic="off_topic")
        self.assertEqual(self.state.disposition, ObservationDisposition.CONTINUE)
        await self.observe(self.turn("fourth joke"), topic="off_topic")
        self.assertEqual(self.state.disposition, ObservationDisposition.CLOSE_OFF_TOPIC)
        await self.observe(self.turn("status"), topic="relevant")
        self.assertEqual(self.state.disposition, ObservationDisposition.CLOSE_OFF_TOPIC)

    async def test_hazard_preempts_close_and_suppresses_late_routine(self):
        for text in ("joke", "capital", "weather"):
            await self.observe(self.turn(text), topic="off_topic")
        candidate = self.turn("Smoke")
        partial = replace(candidate, final=False)
        result = await self.observe(partial, safety="danger", safety_evidence="Smoke")
        self.assertEqual(self.state.disposition, ObservationDisposition.ESCALATE)
        self.assertEqual(self.state.revision(), ObservationRevision(1, 1, 0))
        await self.state.observed(candidate, result)
        await self.observe(self.turn("ordinary"), topic="relevant")
        self.assertEqual(len(self.state.turns), 3)
        self.assertEqual(self.state.disposition, ObservationDisposition.ESCALATE)

    async def test_stale_or_failed_observation_requires_clarification(self):
        stale = self.turn("address")
        result = ObservationResult(
            replace(source(stale), workflow_revision=0, issue_revision=0),
            SemanticObservation.model_validate(observation()),
        )
        await self.state.advance(ObservationRevision(1, 0, 0), 1, 0)
        await self.state.observed(stale, result)
        self.assertFalse(self.state.turns)
        self.assertEqual(self.state.disposition, ObservationDisposition.CLARIFY)

        other = ObservationState("call-1", 1)
        candidate = self.turn("request")
        value = replace(source(candidate), workflow_revision=0, issue_revision=0)
        await other.unavailable(candidate, value)
        self.assertEqual(other.disposition, ObservationDisposition.CLARIFY)
        await other.observed(
            candidate, ObservationResult(value, SemanticObservation.model_validate(observation()))
        )
        self.assertEqual(other.disposition, ObservationDisposition.CONTINUE)
        await other.unavailable(replace(candidate, final=False), value)
        self.assertEqual(other.disposition, ObservationDisposition.CONTINUE)

    async def test_inferred_boundary_counts_as_best_effort_off_topic_turn(self):
        candidate = replace(self.turn("tell me a joke"), boundary_inferred=True)
        await self.observe(candidate, topic="off_topic")
        self.assertEqual(self.state.off_topic_streak, 1)
        self.assertEqual(self.state.disposition, ObservationDisposition.CONTINUE)

    async def test_partial_and_replayed_turns_do_not_consume_off_topic_budget(self):
        candidate = self.turn("joke")
        partial = replace(candidate, final=False)
        await self.observe(partial, topic="off_topic")
        self.assertEqual(self.state.off_topic_streak, 0)
        result = await self.observe(candidate, topic="off_topic")
        await self.state.observed(candidate, result)
        self.assertEqual(self.state.off_topic_streak, 1)
        self.assertEqual(len(self.state.turns), 1)

    async def test_pending_input_blocks_transitions_until_final_observation(self):
        candidate = self.turn("A service request")
        self.state.input_pending(replace(candidate, final=False))
        revision = self.state.revision()
        self.assertEqual(self.state.disposition, ObservationDisposition.OBSERVING)
        with self.assertRaises(ValueError):
            await self.state.advance(revision, 1, 0)
        await self.observe(candidate, issue_description=None)
        self.assertEqual(self.state.disposition, ObservationDisposition.CONTINUE)
        await self.state.advance(revision, 1, 0)

    async def test_late_overlap_marks_prior_result_uncertain_even_if_it_arrives_late(self):
        first = self.turn("no")
        overlap = replace(
            self.turn("actually"), final=False, uncertain=True, overlaps_turn_ids=(first.turn_id,)
        )
        self.state.input_pending(overlap)
        await self.observe(first, topic="off_topic")
        self.assertTrue(self.state.turns[0].uncertain)
        self.assertEqual(self.state.off_topic_streak, 0)
        self.assertEqual(self.state.disposition, ObservationDisposition.OBSERVING)

    async def test_late_overlap_cancels_pending_off_topic_close(self):
        for text in ("one", "two", "three"):
            candidate = self.turn(text)
            await self.observe(candidate, topic="off_topic")
        self.assertEqual(self.state.disposition, ObservationDisposition.CLOSE_OFF_TOPIC)
        continuation = replace(
            self.turn("continuation"), final=False, uncertain=True,
            overlaps_turn_ids=(candidate.turn_id,),
        )
        self.state.input_pending(continuation)
        self.assertEqual(self.state.disposition, ObservationDisposition.OBSERVING)
        self.assertEqual(self.state.off_topic_streak, 0)

    async def test_unavailable_or_stale_turn_breaks_off_topic_streak(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                state = ObservationState("call-1", 1)
                first = self.turn(f"joke-{stale}")
                first_source = replace(source(first), workflow_revision=0, issue_revision=0)
                result = ObservationResult(
                    first_source, SemanticObservation.model_validate(observation(topic="off_topic"))
                )
                await state.observed(first, result)
                candidate = self.turn(f"unclassified-{stale}")
                candidate_source = replace(source(candidate), workflow_revision=0, issue_revision=0)
                if stale:
                    await state.advance(state.revision(), 1, 0)
                    result = ObservationResult(
                        candidate_source,
                        SemanticObservation.model_validate(observation(topic="off_topic")),
                    )
                    await state.observed(candidate, result)
                else:
                    await state.unavailable(candidate, candidate_source)
                self.assertEqual(state.off_topic_streak, 0)
                self.assertEqual(state.disposition, ObservationDisposition.CLARIFY)
                await state.close()

    async def test_explicit_clarification_is_revision_checked_and_replay_safe(self):
        candidate = self.turn("address")
        value = replace(source(candidate), workflow_revision=0, issue_revision=0)
        await self.state.advance(ObservationRevision(1, 0, 0), 1, 0)
        result = ObservationResult(value, SemanticObservation.model_validate(observation()))
        await self.state.observed(candidate, result)
        self.assertEqual(self.state.pending_clarifications, frozenset({candidate.turn_id}))
        with self.assertRaises(ValueError):
            await self.state.resolve_clarification(ObservationRevision(1, 0, 0), candidate.turn_id)
        await self.state.resolve_clarification(ObservationRevision(1, 1, 0), candidate.turn_id)
        self.assertEqual(self.state.disposition, ObservationDisposition.CONTINUE)
        self.assertEqual(self.state.revision(), ObservationRevision(1, 2, 0))
        await self.state.observed(candidate, result)
        await self.state.unavailable(candidate, value)
        self.assertEqual(self.state.disposition, ObservationDisposition.CONTINUE)

    async def test_native_recovery_requires_complete_current_caller_evidence(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                state = ObservationState("call-1", 1)
                self.assembler = TranscriptAssembler()
                failed = self.turn("unclassified native evidence")
                failed_source = replace(
                    source(failed), workflow_revision=0, issue_revision=0, event_driven=True,
                )
                value = SemanticObservation.model_validate(observation(
                    intent=None, issue_description=None, consecutive_off_topic_turns=0,
                ))
                if stale:
                    await state.advance(state.revision(), 1, 0)
                    await state.observed(failed, ObservationResult(failed_source, value))
                else:
                    await state.unavailable(failed, failed_source)
                other = self.turn("unrelated fresh evidence")
                other_source = replace(
                    source(other), workflow_revision=state.revision().workflow_revision,
                    issue_revision=0, event_driven=True,
                )
                await state.observed(other, ObservationResult(other_source, value))
                self.assertEqual(state.disposition, ObservationDisposition.CLARIFY)
                combined = replace(
                    self.turn("unclassified native evidence clarified"),
                    event_ids=(*failed.event_ids, *other.event_ids),
                )
                combined_source = replace(
                    source(combined), workflow_revision=state.revision().workflow_revision,
                    issue_revision=0, event_driven=True,
                )
                await state.observed(combined, ObservationResult(combined_source, value))
                self.assertFalse(state.pending_clarifications)
                self.assertEqual(state.disposition, ObservationDisposition.CONTINUE)
                await state.unavailable(failed, failed_source)
                self.assertEqual(state.disposition, ObservationDisposition.CONTINUE)
                await state.close()

    async def test_hazard_prevents_resolving_pending_clarification(self):
        candidate = self.turn("request")
        value = replace(source(candidate), workflow_revision=0, issue_revision=0)
        await self.state.unavailable(candidate, value)
        hazard = self.turn("Smoke")
        await self.observe(hazard, safety="danger", safety_evidence="Smoke")
        with self.assertRaises(ValueError):
            await self.state.resolve_clarification(self.state.revision(), candidate.turn_id)
        self.assertEqual(self.state.disposition, ObservationDisposition.ESCALATE)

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
        result = ObservationResult(value, SemanticObservation.model_validate(observation()))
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
        result = ObservationResult(first_source, SemanticObservation.model_validate(observation()))
        await state.observed(first, result)
        second = self.turn("second")
        second_source = replace(source(second), workflow_revision=0, issue_revision=0)
        with self.assertRaisesRegex(ValueError, "provenance"):
            await state.unavailable(second, first_source)
        with self.assertRaisesRegex(RuntimeError, "turn limit"):
            await state.unavailable(second, second_source)
