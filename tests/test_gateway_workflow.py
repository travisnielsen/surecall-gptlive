import asyncio
import unittest
from dataclasses import replace

from surecall_gateway.calls import Call
from surecall_gateway.intake import DuplicateResult
from surecall_gateway.observation_state import ObservationDisposition, ObservationState
from surecall_gateway.semantic import ObservationInput, ObservationResult, SemanticObservation
from surecall_gateway.spoken_evidence import (
    SAFETY_QUESTION,
    TEXT_UPDATES_QUESTION,
    IntakePromptEvidence,
    SafetyQuestionEvidence,
    issue_review_prompt,
)
from surecall_gateway.transcript import TranscriptCandidate
from surecall_gateway.workflow import CallWorkflow, OperationKind, WorkflowPhase
from tests.test_gateway_semantic import observation


class CallWorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.call = Call("handle", "event", b"context", 0, connection_id="connection")
        self.observations = ObservationState(self.call.diagnostic_id, 1)
        self.workflow = CallWorkflow(self.call, self.observations)

    async def observe(
        self, turn_id, text, *, uncertain=False, start_ms=None, end_ms=None, **fields
    ):
        candidate = TranscriptCandidate(
            turn_id, (f"event-{turn_id}",), text, True, uncertain, False, start_ms, end_ms
        )
        revision = self.observations.revision()
        source = ObservationInput(
            self.call.diagnostic_id,
            turn_id,
            candidate.event_ids,
            revision.generation,
            revision.workflow_revision,
            revision.issue_revision,
            text,
        )
        result = ObservationResult(
            source, SemanticObservation.model_validate(observation(**fields))
        )
        await self.observations.observed(candidate, result)
        return candidate, source

    async def test_routes_intent_without_losing_other_facts(self):
        await self.observe(
            "1",
            "100 Wacker in Chicago, broken light",
            intent="new_issue",
            street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
            city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
            issue_description="broken light",
        )
        revision = self.workflow.snapshot.revision
        await self.workflow.select_intent(revision, "1")
        self.assertEqual(self.workflow.snapshot.phase, WorkflowPhase.INTAKE)
        self.assertEqual(self.workflow.snapshot.revision.workflow_revision, 1)
        self.assertEqual(self.observations.turns[0].observation.city[0].value, "Chicago")
        with self.assertRaises(ValueError):
            await self.workflow.select_intent(revision, "1")

    async def test_only_one_concurrent_selection_can_advance(self):
        await self.observe("1", "status", intent="status")
        await self.observe("2", "new issue", intent="new_issue")
        revision = self.workflow.snapshot.revision
        results = await asyncio.gather(
            self.workflow.select_intent(revision, "1"),
            self.workflow.select_intent(revision, "2"),
            return_exceptions=True,
        )
        self.assertEqual(sum(result is None for result in results), 1)
        self.assertEqual(sum(isinstance(result, ValueError) for result in results), 1)
        self.assertEqual(self.workflow.snapshot.phase, WorkflowPhase.STATUS)

    async def test_draft_changes_advance_issue_revision_and_stale_edits_fail(self):
        await self.observe("1", "broken light", intent="new_issue")
        await self.workflow.select_intent(self.workflow.snapshot.revision, "1")
        before = self.workflow.snapshot.revision
        await self.workflow.set_issue_description(before, "Elevator light is broken")
        snapshot = self.workflow.snapshot
        self.assertEqual(snapshot.intake.issue_revision, 1)
        self.assertEqual(snapshot.revision.issue_revision, 1)
        self.assertFalse(snapshot.intake.safety_cleared)
        with self.assertRaises(ValueError):
            await self.workflow.set_issue_description(before, "stale edit")
        await self.workflow.set_issue_description(snapshot.revision, "Light and door are broken")
        self.assertEqual(self.workflow.snapshot.intake.issue_revision, 2)
        self.assertFalse(self.workflow.snapshot.intake.approved)

    async def test_inferred_safety_answer_clears_after_the_question(self):
        await self.observe("issue", "broken light", intent="new_issue")
        await self.workflow.select_intent(self.workflow.snapshot.revision, "issue")
        await self.workflow.set_issue_description(self.workflow.snapshot.revision, "broken light")
        tracker = SafetyQuestionEvidence(self.call.diagnostic_id)
        tracker.arm(1, after_ms=1000)
        question = tracker.feed(
            {
                "type": "session.output_transcript.delta",
                "event_id": "question",
                "delta": SAFETY_QUESTION,
                "start_ms": 1100,
                "end_ms": 2000,
            }
        )
        self.assertIsNotNone(question)
        await self.workflow.record_safety_question(self.workflow.snapshot.revision, question)
        candidate = TranscriptCandidate(
            "answer",
            ("event-answer",),
            "Nobody is hurt",
            True,
            False,
            True,
            2100,
            2200,
        )
        revision = self.observations.revision()
        source = ObservationInput(
            self.call.diagnostic_id,
            "answer",
            candidate.event_ids,
            revision.generation,
            revision.workflow_revision,
            revision.issue_revision,
            "Nobody is hurt",
        )
        result = ObservationResult(
            source,
            SemanticObservation.model_validate(
                observation(safety="no_danger", safety_evidence="Nobody is hurt")
            ),
        )
        await self.observations.observed(candidate, result)
        await self.workflow.record_safety_answer(self.workflow.snapshot.revision, "answer")
        self.assertTrue(self.workflow.snapshot.intake.safety_cleared)

    async def test_safety_clearance_requires_current_question_and_later_answer(self):
        await self.observe("issue", "broken light", intent="new_issue")
        await self.workflow.select_intent(self.workflow.snapshot.revision, "issue")
        await self.workflow.set_issue_description(self.workflow.snapshot.revision, "broken light")
        await self.observe(
            "early",
            "Nobody is hurt",
            start_ms=900,
            end_ms=1000,
            safety="no_danger",
            safety_evidence="Nobody is hurt",
        )
        tracker = SafetyQuestionEvidence(self.call.diagnostic_id)
        tracker.arm(1, after_ms=1000)
        question = tracker.feed(
            {
                "type": "session.output_transcript.delta",
                "event_id": "question",
                "delta": SAFETY_QUESTION,
                "start_ms": 1100,
                "end_ms": 2000,
            }
        )
        self.assertIsNotNone(question)
        with self.assertRaises(ValueError):
            await self.workflow.record_safety_question(
                self.workflow.snapshot.revision, replace(question, call_id="other-call")
            )
        await self.workflow.record_safety_question(self.workflow.snapshot.revision, question)
        with self.assertRaises(ValueError):
            await self.workflow.record_safety_answer(self.workflow.snapshot.revision, "early")
        self.assertFalse(self.workflow.snapshot.intake.safety_cleared)
        await self.observe(
            "answer",
            "Nobody is hurt",
            start_ms=2100,
            end_ms=2200,
            safety="no_danger",
            safety_evidence="Nobody is hurt",
        )
        await self.workflow.record_safety_answer(self.workflow.snapshot.revision, "answer")
        self.assertTrue(self.workflow.snapshot.intake.safety_cleared)
        await self.workflow.set_issue_description(
            self.workflow.snapshot.revision, "door also broken"
        )
        self.assertFalse(self.workflow.snapshot.intake.safety_cleared)
        with self.assertRaises(ValueError):
            await self.workflow.record_safety_question(self.workflow.snapshot.revision, question)

    async def test_review_and_text_choice_require_current_prompt_and_later_answer(self):
        await self.observe("issue", "broken light", intent="new_issue")
        await self.workflow.select_intent(self.workflow.snapshot.revision, "issue")
        await self.workflow.set_issue_description(self.workflow.snapshot.revision, "broken light")
        tracker = SafetyQuestionEvidence(self.call.diagnostic_id)
        tracker.arm(1, after_ms=0)
        question = tracker.feed(
            {
                "type": "session.output_transcript.delta",
                "event_id": "safety",
                "delta": SAFETY_QUESTION,
                "start_ms": 10,
                "end_ms": 20,
            }
        )
        self.assertIsNotNone(question)
        await self.workflow.record_safety_question(self.workflow.snapshot.revision, question)
        await self.observe(
            "safe",
            "Nobody is hurt",
            start_ms=30,
            end_ms=40,
            safety="no_danger",
            safety_evidence="Nobody is hurt",
        )
        await self.workflow.record_safety_answer(self.workflow.snapshot.revision, "safe")
        await self.workflow.record_duplicate(self.workflow.snapshot.revision, DuplicateResult.CLEAR)
        review = IntakePromptEvidence(
            self.call.diagnostic_id, 1, issue_review_prompt("broken light")
        )
        review.arm(after_ms=40)
        prompt = review.feed(
            {
                "type": "session.output_transcript.delta",
                "event_id": "review",
                "delta": issue_review_prompt("broken light"),
                "start_ms": 50,
                "end_ms": 60,
            }
        )
        self.assertIsNotNone(prompt)
        with self.assertRaises(ValueError):
            await self.workflow.record_review_prompt(
                self.workflow.snapshot.revision, replace(prompt, call_id="other-call")
            )
        await self.workflow.record_review_prompt(self.workflow.snapshot.revision, prompt)
        await self.observe("early", "No changes", start_ms=55, end_ms=59, review_decision="approve")
        with self.assertRaises(ValueError):
            await self.workflow.record_review_approval(self.workflow.snapshot.revision, "early")
        await self.observe(
            "approved", "No changes", start_ms=70, end_ms=80, review_decision="approve"
        )
        await self.workflow.record_review_approval(self.workflow.snapshot.revision, "approved")
        offer = IntakePromptEvidence(self.call.diagnostic_id, 1, TEXT_UPDATES_QUESTION)
        offer.arm(after_ms=80)
        offer_evidence = offer.feed(
            {
                "type": "session.output_transcript.delta",
                "event_id": "offer",
                "delta": TEXT_UPDATES_QUESTION,
                "start_ms": 90,
                "end_ms": 100,
            }
        )
        self.assertIsNotNone(offer_evidence)
        await self.workflow.record_text_offer(self.workflow.snapshot.revision, offer_evidence)
        await self.observe("decline", "No texts", start_ms=110, end_ms=120, sms_decision="decline")
        await self.workflow.record_text_choice(self.workflow.snapshot.revision, "decline")
        self.assertFalse(self.workflow.snapshot.intake.text_updates)
        await self.workflow.set_issue_description(self.workflow.snapshot.revision, "door broken")
        self.assertIsNone(self.workflow.snapshot.intake.text_updates)
        with self.assertRaises(ValueError):
            await self.workflow.record_text_offer(self.workflow.snapshot.revision, offer_evidence)

    async def test_uncertain_or_missing_observation_cannot_advance(self):
        await self.observe("1", "status", uncertain=True, intent="status")
        revision = self.workflow.snapshot.revision
        for turn_id in ("1", "missing"):
            with self.assertRaises(ValueError):
                await self.workflow.select_intent(revision, turn_id)
        self.assertEqual(self.workflow.snapshot.revision, revision)
        self.assertEqual(self.workflow.snapshot.phase, WorkflowPhase.RESOLVE_INTENT)

    async def test_hazard_and_unavailable_turns_block_routing(self):
        await self.observe("1", "status", intent="status")
        candidate, source = await self.observe("2", "unclear", intent=None)
        await self.observations.unavailable(
            replace(candidate, turn_id="3"), replace(source, turn_id="3")
        )
        with self.assertRaises(ValueError):
            await self.workflow.select_intent(self.workflow.snapshot.revision, "1")
        hazard = replace(candidate, turn_id="4", text="Smoke")
        hazard_source = replace(source, turn_id="4", utterance="Smoke")
        result = ObservationResult(
            hazard_source,
            SemanticObservation.model_validate(
                observation(safety="danger", safety_evidence="Smoke")
            ),
        )
        await self.observations.observed(hazard, result)
        self.assertEqual(self.workflow.snapshot.disposition, ObservationDisposition.ESCALATE)
        with self.assertRaises(ValueError):
            await self.workflow.select_intent(self.workflow.snapshot.revision, "1")
        self.assertEqual(self.workflow.snapshot.phase, WorkflowPhase.RESOLVE_INTENT)

    async def test_interpreted_hazards_preempt_each_major_phase(self):
        hazards = (
            "Someone cannot get out",
            "Someone is injured",
            "There is a medical emergency",
            "There is a fire",
            "The elevator is very hot",
            "There is smoke",
            "The fire alarm is sounding",
            "Someone is in immediate danger",
        )
        for phase in (
            WorkflowPhase.RESOLVE_INTENT,
            WorkflowPhase.INTAKE,
            WorkflowPhase.STATUS,
            WorkflowPhase.CALL_CLOSE,
        ):
            for hazard in hazards:
                with self.subTest(phase=phase, hazard=hazard):
                    self.setUp()
                    if phase is not WorkflowPhase.RESOLVE_INTENT:
                        intent = "new_issue" if phase is WorkflowPhase.INTAKE else "status"
                        await self.observe("intent", "service request", intent=intent)
                        await self.workflow.select_intent(self.workflow.snapshot.revision, "intent")
                    if phase is WorkflowPhase.CALL_CLOSE:
                        await self.workflow.begin_close(self.workflow.snapshot.revision)
                    self.assertEqual(self.workflow.snapshot.phase, phase)
                    await self.observe("hazard", hazard, safety="danger", safety_evidence=hazard)
                    self.assertEqual(
                        self.workflow.snapshot.disposition, ObservationDisposition.ESCALATE
                    )
                    self.assertTrue(self.workflow.snapshot.intake.escalated)
                    with self.assertRaises(ValueError):
                        await self.workflow.track_operation(
                            self.workflow.snapshot.revision, OperationKind.STATUS
                        )

    async def test_foreign_or_closed_call_cannot_use_state(self):
        other = Call("other", "other-event", b"other", 0, connection_id="other-connection")
        with self.assertRaises(ValueError):
            CallWorkflow(other, self.observations)
        await self.observe("1", "status", intent="status")
        self.call.closed.set()
        with self.assertRaises(ValueError):
            await self.workflow.select_intent(self.workflow.snapshot.revision, "1")

    async def test_pending_operation_is_revision_fenced_and_replay_safe(self):
        operation = await self.workflow.track_operation(
            self.workflow.snapshot.revision, OperationKind.STATUS
        )
        self.assertEqual(self.workflow.snapshot.pending, operation)
        with self.assertRaises(ValueError):
            await self.workflow.track_operation(
                self.workflow.snapshot.revision, OperationKind.STATUS
            )
        await self.observations.advance(
            operation.revision, operation.revision.workflow_revision + 1, 0
        )
        with self.assertRaises(ValueError):
            await self.workflow.finish_operation(operation)
        await self.workflow.abandon_operation(self.workflow.snapshot.revision, operation)
        self.assertIsNone(self.workflow.snapshot.pending)
        with self.assertRaises(ValueError):
            await self.workflow.abandon_operation(self.workflow.snapshot.revision, operation)

    async def test_hazard_fences_inflight_operation_without_claiming_cancellation(self):
        operation = await self.workflow.track_operation(
            self.workflow.snapshot.revision, OperationKind.CREATE
        )
        await self.observe("hazard", "Smoke", safety="danger", safety_evidence="Smoke")
        self.assertEqual(self.workflow.snapshot.disposition, ObservationDisposition.ESCALATE)
        self.assertTrue(self.workflow.snapshot.intake.escalated)
        self.assertEqual(self.workflow.snapshot.pending, operation)
        with self.assertRaises(ValueError):
            await self.workflow.finish_operation(operation)

    async def test_hazard_seen_before_workflow_creation_remains_latched(self):
        state = ObservationState(self.call.diagnostic_id, 2)
        candidate = TranscriptCandidate("1", ("event-1",), "Smoke", False, False, False)
        source = ObservationInput(self.call.diagnostic_id, "1", ("event-1",), 2, 0, 0, "Smoke")
        result = ObservationResult(
            source,
            SemanticObservation.model_validate(
                observation(safety="danger", safety_evidence="Smoke")
            ),
        )
        await state.observed(candidate, result)
        workflow = CallWorkflow(self.call, state)
        self.assertEqual(workflow.snapshot.disposition, ObservationDisposition.ESCALATE)
        self.assertTrue(workflow.snapshot.intake.escalated)

    async def test_operation_tokens_are_call_scoped_and_finish_once(self):
        operation = await self.workflow.track_operation(
            self.workflow.snapshot.revision, OperationKind.STATUS
        )
        other_call = Call("other", "other-event", b"other", 0, connection_id="other-connection")
        other_state = ObservationState(other_call.diagnostic_id, 1)
        other = CallWorkflow(other_call, other_state)
        await other.track_operation(other.snapshot.revision, OperationKind.STATUS)
        with self.assertRaises(ValueError):
            await other.finish_operation(operation)
        await self.workflow.finish_operation(operation)
        self.assertIsNone(self.workflow.snapshot.pending)
        with self.assertRaises(ValueError):
            await self.workflow.finish_operation(operation)

    async def test_unavailable_observation_prevents_finishing_pending_operation(self):
        operation = await self.workflow.track_operation(
            self.workflow.snapshot.revision, OperationKind.STATUS
        )
        candidate = TranscriptCandidate("1", ("event-1",), "unknown", True, False, True)
        revision = operation.revision
        source = ObservationInput(
            self.call.diagnostic_id,
            "1",
            ("event-1",),
            revision.generation,
            revision.workflow_revision,
            revision.issue_revision,
            "unknown",
        )
        await self.observations.unavailable(candidate, source)
        with self.assertRaises(ValueError):
            await self.workflow.finish_operation(operation)
        self.assertEqual(self.workflow.snapshot.pending, operation)

    async def test_observation_close_clears_workflow_facts_and_tracking(self):
        await self.observe("1", "broken light", intent="new_issue")
        await self.workflow.select_intent(self.workflow.snapshot.revision, "1")
        await self.workflow.set_issue_description(self.workflow.snapshot.revision, "broken light")
        await self.workflow.track_operation(self.workflow.snapshot.revision, OperationKind.CREATE)
        await self.observations.close()
        snapshot = self.workflow.snapshot
        self.assertEqual(snapshot.phase, WorkflowPhase.CLOSED)
        self.assertEqual(snapshot.disposition, ObservationDisposition.CLOSED)
        self.assertEqual(snapshot.intake.description, "")
        self.assertIsNone(snapshot.pending)
