import asyncio
import unittest
from dataclasses import replace
from types import SimpleNamespace

from surecall_gateway.calls import Call
from surecall_gateway.live_directives import Directive, LiveDirectives
from surecall_gateway.observation_state import ObservationDisposition, ObservationState
from surecall_gateway.semantic import ObservationInput, ObservationResult, SemanticObservation
from surecall_gateway.transcript import TranscriptCandidate
from surecall_gateway.workflow import CallWorkflow, WorkflowPhase
from tests.test_gateway_semantic import observation


class GuardedSender:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.events = []

    async def send(self, event, guard):
        self.started.set()
        await self.release.wait()
        if not guard():
            return False
        self.events.append(event)
        return True


class LiveDirectivesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.call = Call("handle", "event", b"context", 0, connection_id="connection")
        self.state = ObservationState(self.call.diagnostic_id, 1)
        self.workflow = CallWorkflow(self.call, self.state)
        self.sender = GuardedSender()
        self.directives = LiveDirectives(self.workflow, self.sender.send)

    async def observe(self, turn_id, text, **fields):
        candidate = TranscriptCandidate(turn_id, (turn_id,), text, True, False, False)
        revision = self.state.revision()
        source = ObservationInput(
            self.call.diagnostic_id,
            turn_id,
            (turn_id,),
            revision.generation,
            revision.workflow_revision,
            revision.issue_revision,
            text,
        )
        result = ObservationResult(
            source, SemanticObservation.model_validate(observation(**fields))
        )
        await self.state.observed(candidate, result)

    async def test_fixed_guidance_is_gated_by_phase_and_issue_revision(self):
        self.sender.release.set()
        initial = self.workflow.snapshot
        self.assertTrue(await self.directives.append(Directive.RESOLVE_INTENT, initial))
        self.assertFalse(await self.directives.append(Directive.STATUS, initial))
        await self.observe("1", "broken light", intent="new_issue")
        await self.workflow.select_intent(self.workflow.snapshot.revision, "1")
        self.assertFalse(
            await self.directives.append(Directive.SAFETY_QUESTION, self.workflow.snapshot)
        )
        await self.workflow.set_issue_description(self.workflow.snapshot.revision, "broken light")
        self.assertTrue(
            await self.directives.append(Directive.SAFETY_QUESTION, self.workflow.snapshot)
        )
        event = self.sender.events[-1]
        self.assertEqual(event["type"], "session.thinking.append")
        self.assertIn(
            "Before we continue, is anyone trapped, hurt, or otherwise in immediate danger?",
            event["content"],
        )
        self.assertIsNone(self.state.turns[0].expected_answer)
        self.assertFalse(self.workflow.snapshot.intake.safety_cleared)

    async def test_detected_hazard_suppresses_queued_routine_guidance(self):
        pending = asyncio.create_task(
            self.directives.append(Directive.RESOLVE_INTENT, self.workflow.snapshot)
        )
        await self.sender.started.wait()
        await self.observe("hazard", "Smoke", safety="danger", safety_evidence="Smoke")
        self.sender.release.set()
        self.assertFalse(await pending)
        self.assertEqual(self.sender.events, [])
        self.assertTrue(
            await self.directives.append(Directive.ANNOUNCE_TRANSFER, self.workflow.snapshot)
        )
        self.assertIn("going to transfer", self.sender.events[0]["content"])
        self.assertNotIn("transfer is complete.", self.sender.events[0]["content"])

    async def test_requested_transfer_announcement_remains_valid_when_hazard_arrives(self):
        requested = replace(self.workflow.snapshot, phase=WorkflowPhase.TRANSFERRING)
        workflow = SimpleNamespace(snapshot=requested)
        directives = LiveDirectives(workflow, self.sender.send)
        pending = asyncio.create_task(directives.append(Directive.ANNOUNCE_TRANSFER, requested))
        await self.sender.started.wait()
        workflow.snapshot = replace(requested, disposition=ObservationDisposition.ESCALATE)
        self.sender.release.set()
        self.assertTrue(await pending)
        self.assertIn("going to transfer", self.sender.events[0]["content"])

    async def test_requested_transfer_announcement_survives_unclassified_input(self):
        requested = replace(self.workflow.snapshot, phase=WorkflowPhase.TRANSFERRING)
        workflow = SimpleNamespace(snapshot=requested)
        directives = LiveDirectives(workflow, self.sender.send)
        pending = asyncio.create_task(directives.append(Directive.ANNOUNCE_TRANSFER, requested))
        await self.sender.started.wait()
        workflow.snapshot = replace(requested, disposition=ObservationDisposition.OBSERVING)
        self.sender.release.set()
        self.assertTrue(await pending)

    async def test_new_observation_invalidates_pending_routine_guidance(self):
        pending = asyncio.create_task(
            self.directives.append(Directive.RESOLVE_INTENT, self.workflow.snapshot)
        )
        await self.sender.started.wait()
        await self.observe("1", "I want status", intent="status")
        self.sender.release.set()
        self.assertFalse(await pending)
        self.assertEqual(self.sender.events, [])

    async def test_snapshot_from_another_call_cannot_authorize_guidance(self):
        other = Call("other", "other-event", b"other", 0, connection_id="other-connection")
        other_state = ObservationState(other.diagnostic_id, 1)
        other_workflow = CallWorkflow(other, other_state)
        self.sender.release.set()
        self.assertFalse(
            await self.directives.append(Directive.RESOLVE_INTENT, other_workflow.snapshot)
        )
        self.assertEqual(self.sender.events, [])

    async def test_off_topic_guidance_is_gated_by_consecutive_turns(self):
        self.sender.release.set()
        for number in range(1, 4):
            await self.observe(str(number), f"off topic {number}", topic="off_topic")
            snapshot = self.workflow.snapshot
            if number < 3:
                self.assertTrue(await self.directives.append(Directive.REDIRECT, snapshot))
                self.assertFalse(await self.directives.append(Directive.CLOSE_OFF_TOPIC, snapshot))
            else:
                self.assertFalse(await self.directives.append(Directive.REDIRECT, snapshot))
                self.assertTrue(await self.directives.append(Directive.CLOSE_OFF_TOPIC, snapshot))
