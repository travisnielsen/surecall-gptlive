import asyncio
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from gateway.call_context import CustomerAddress, OpenOrder
from gateway.call_observer import CallerObservation, ObservationInput, ObservationResult
from gateway.calls import Call
from gateway.live_directives import Directive, LiveDirectives, OrderContext
from gateway.observation_state import ObservationDisposition, ObservationState
from gateway.spoken_evidence import (
    CLOSE_QUESTION,
    SAFETY_QUESTION,
    SAFETY_RECHECK_QUESTION,
    issue_review_prompt,
)
from gateway.transcript import TranscriptCandidate
from gateway.workflow import CallWorkflow, DuplicateResult, WorkflowPhase
from tests.test_gateway_call_observer import observation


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

    async def test_large_content_is_correlated_bounded_and_stale_parts_stop(self):
        directives = LiveDirectives(
            self.workflow, self.sender.send, delegation_id=lambda: "checkpoint",
        )
        content = "Verified instruction: " + "é" * 512
        event = {"type": "session.thinking.append", "event_id": "instruction",
                 "delegation_id": "checkpoint", "content": content}
        self.sender.release.set()
        self.assertTrue(await directives._bounded_send(event, lambda: True))
        self.assertGreater(len(self.sender.events), 1)
        self.assertTrue(all(
            len(item["content"].encode("utf-8")) <= 500
            and item["delegation_id"] == "checkpoint" for item in self.sender.events
        ))
        self.assertEqual(self.sender.events[-1]["event_id"], "instruction")
        self.assertIn("Final part", self.sender.events[-1]["content"])
        self.assertEqual(
            "".join(item["content"].split("acting. ", 1)[-1].split(
                "instruction. ", 1,
            )[-1] for item in self.sender.events),
            content,
        )
        self.sender.events.clear()
        self.assertFalse(await directives._bounded_send(
            event, lambda: len(self.sender.events) < 1,
        ))
        self.assertEqual(len(self.sender.events), 1)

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
            source, CallerObservation.model_validate(observation(**fields))
        )
        await self.state.observed(candidate, result)

    async def test_fixed_guidance_is_gated_by_phase_and_issue_revision(self):
        self.sender.release.set()
        initial = self.workflow.snapshot
        self.assertFalse(await self.directives.append(Directive.STATUS, initial))
        await self.observe("1", "broken light", intent="new_issue")
        await self.workflow.select_intent(self.workflow.snapshot.revision, "1")
        self.assertFalse(
            await self.directives.append(Directive.SAFETY_QUESTION, self.workflow.snapshot)
        )
        await self.workflow.set_issue_description(self.workflow.snapshot.revision, "broken light")
        self.assertTrue(await self.directives.append(Directive.INTAKE, self.workflow.snapshot))
        content = self.sender.events[-1]["content"]
        self.assertIn("address components", content)
        self.assertNotIn("specific issue details", content)
        self.assertIn("do not ask again", content)
        self.assertTrue(
            await self.directives.append(Directive.SAFETY_QUESTION, self.workflow.snapshot)
        )
        event = self.sender.events[-1]
        self.assertEqual(event["type"], "session.commentary.append")
        self.assertEqual(
            event["content"],
            "Before we continue, is anyone trapped, hurt, or otherwise in immediate danger?",
        )
        self.assertIsNone(self.state.turns[0].expected_answer)
        self.assertFalse(self.workflow.snapshot.intake.safety_cleared)
        self.assertTrue(
            await self.directives.append(Directive.SAFETY_QUESTION, self.workflow.snapshot)
        )
        self.assertEqual(self.sender.events[-1]["type"], "session.thinking.append")

    async def test_changed_issue_uses_follow_up_safety_question_and_resends_stay_quiet(self):
        self.sender.release.set()
        await self.observe("1", "broken light", intent="new_issue")
        await self.workflow.select_intent(self.workflow.snapshot.revision, "1")
        await self.workflow.set_issue_description(self.workflow.snapshot.revision, "broken light")
        original = self.workflow.snapshot
        self.assertTrue(await self.directives.append(Directive.SAFETY_QUESTION, original))
        self.assertEqual(self.sender.events[-1]["content"], SAFETY_QUESTION)
        await self.workflow.set_issue_description(
            original.revision, "broken light on the third floor"
        )
        changed = self.workflow.snapshot
        self.assertFalse(await self.directives.append(Directive.SAFETY_QUESTION, original))
        self.assertTrue(await self.directives.append(Directive.SAFETY_QUESTION, changed))
        self.assertEqual(self.sender.events[-1]["type"], "session.commentary.append")
        self.assertEqual(self.sender.events[-1]["content"], SAFETY_RECHECK_QUESTION)
        self.assertTrue(await self.directives.append(Directive.SAFETY_QUESTION, changed))
        self.assertEqual(self.sender.events[-1]["type"], "session.thinking.append")
        self.assertIn(SAFETY_RECHECK_QUESTION, self.sender.events[-1]["content"])
        self.assertFalse(changed.intake.safety_cleared)

    async def test_issue_read_back_is_spoken_once_and_long_lines_stay_on_thinking(self):
        def review(description, revision):
            return replace(
                self.workflow.snapshot, phase=WorkflowPhase.INTAKE,
                disposition=ObservationDisposition.CONTINUE,
                intake=replace(
                    self.workflow.snapshot.intake, description=description,
                    issue_revision=revision, safety_cleared=True,
                    duplicate=DuplicateResult.CLEAR,
                ),
            )

        workflow = SimpleNamespace(snapshot=review("Broken light", 1))
        directives = LiveDirectives(workflow, self.sender.send)
        self.sender.release.set()

        async def send():
            self.assertTrue(await directives.intake_prompt(
                Directive.REVIEW_ISSUE, workflow.snapshot, event_id=str(uuid4()),
            ))
            return self.sender.events[-1]

        line = issue_review_prompt("Broken light")
        first = await send()
        self.assertEqual(
            (first["type"], first["content"]), ("session.commentary.append", line)
        )
        resent = await send()
        self.assertEqual(resent["type"], "session.thinking.append")
        self.assertIn(line, resent["content"])
        workflow.snapshot = review("é" * 300, 2)
        self.assertEqual((await send())["type"], "session.thinking.append")

    async def test_status_report_voices_only_speakable_order_numbers(self):
        snapshot = replace(
            self.workflow.snapshot, phase=WorkflowPhase.STATUS,
            disposition=ObservationDisposition.CONTINUE,
            address=SimpleNamespace(ready=True),
        )
        workflow = SimpleNamespace(snapshot=snapshot)
        directives = LiveDirectives(workflow, self.sender.send)
        self.sender.release.set()
        legacy = "DEMO-45aeed02-1fb0-4a57-b9e1-a119fca48bc6-1"
        updated = datetime(2026, 1, 6, 3, tzinfo=UTC)
        self.assertTrue(await directives.status(
            snapshot, allowed=lambda: True,
            order=OpenOrder(
                "48273190", "Door", "AWAITING_PARTS", updated, updated, "Parts ordered.",
            ),
        ))
        event = self.sender.events[0]
        self.assertEqual(event["type"], "session.thinking.append")
        self.assertIn('"work_order_id": "4 8 2 7, 3 1 9 0"', event["content"])
        # Dates are reported in the business timezone, not UTC.
        self.assertIn('"last_updated": "2026-01-05"', event["content"])
        self.assertIn('"note": "Parts ordered."', event["content"])
        self.assertIn(CLOSE_QUESTION, event["content"])
        self.assertNotIn("AWAITING_PARTS", event["content"])
        self.sender.events.clear()
        self.assertTrue(await directives.status(
            snapshot, allowed=lambda: True,
            choices=(OpenOrder(legacy, f"Elevator #3 light out, ref {legacy} 🔧", "OPEN"),),
        ))
        content = self.sender.events[0]["content"]
        self.assertIn('"description": "Elevator 3 light out, ref"', content)
        self.assertNotIn("45aeed02", content)
        self.sender.events.clear()
        self.assertTrue(await directives.status(snapshot, allowed=lambda: True))
        self.assertEqual(
            self.sender.events[0]["content"],
            f"I didn't find any open work orders. {CLOSE_QUESTION}",
        )

    async def test_status_report_names_the_street_and_supplies_other_orders_once(self):
        snapshot = replace(
            self.workflow.snapshot, phase=WorkflowPhase.STATUS,
            disposition=ObservationDisposition.CONTINUE,
            address=SimpleNamespace(ready=True),
        )
        directives = LiveDirectives(SimpleNamespace(snapshot=snapshot), self.sender.send)
        self.sender.release.set()
        order = OpenOrder("10000001", "Door", "OPEN")
        other = OpenOrder("10000002", "Elevator #3 light out", "AWAITING_PARTS")
        await directives.verified_address(
            snapshot, CustomerAddress("100", "Oak Street", "Chicago"), allowed=lambda: True,
        )
        for _ in range(2):
            await directives.status(
                snapshot, allowed=lambda: True, order=order, orders=(order, other),
            )
        first, facts, follow_up = self.sender.events[1:]
        self.assertIn('"street": "100 Oak Street"', first["content"])
        self.assertIn('"other_open_work_orders": 1', first["content"])
        self.assertEqual(facts["type"], "session.thinking.append")
        self.assertIsNone(facts["delegation_id"])
        self.assertIn('"description": "Elevator 3 light out"', facts["content"])
        self.assertEqual(follow_up["type"], "session.thinking.append")
        self.assertIn("already reported", follow_up["content"])

    async def test_oversized_order_facts_keep_only_the_current_order_in_full(self):
        snapshot = replace(
            self.workflow.snapshot, phase=WorkflowPhase.STATUS,
            disposition=ObservationDisposition.CONTINUE,
            address=SimpleNamespace(ready=True),
        )
        directives = LiveDirectives(
            SimpleNamespace(snapshot=snapshot), self.sender.send,
            order_context=OrderContext(max_bytes=10),
        )
        self.sender.release.set()
        created = datetime(2026, 1, 5, 15, tzinfo=UTC)
        order = OpenOrder("10000001", "Door", "OPEN", created)
        other = OpenOrder("10000002", "Hidden description", "OPEN", created)
        await directives.status(
            snapshot, allowed=lambda: True, order=order, orders=(order, other),
        )
        facts = "".join(event["content"] for event in self.sender.events[1:])
        self.assertIn('"other_orders": [{"created": "2026-01-05"}]', facts)
        self.assertNotIn("Hidden description", facts)

    async def off_topic(self, turn_id="redirect"):
        await self.observe(
            turn_id, "joke", topic="off_topic", consecutive_off_topic_turns=1,
        )

    async def test_detected_hazard_suppresses_queued_routine_guidance(self):
        await self.off_topic()
        pending = asyncio.create_task(
            self.directives.append(Directive.REDIRECT, self.workflow.snapshot)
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



    async def test_new_observation_invalidates_pending_routine_guidance(self):
        self.directives = LiveDirectives(
            self.workflow, self.sender.send, delegation_id=lambda: "native-checkpoint",
        )
        with self.assertLogs("gateway.live_directives", level="DEBUG") as logs:
            await self.off_topic()
            pending = asyncio.create_task(
                self.directives.append(Directive.REDIRECT, self.workflow.snapshot)
            )
            await self.sender.started.wait()
            await self.observe("1", "I want status", intent="status")
            self.sender.release.set()
            self.assertFalse(await pending)
        self.assertEqual(self.sender.events, [])
        logged = "\n".join(logs.output)
        self.assertIn("kind=redirect", logged)
        self.assertIn("delegation=native-checkpoint", logged)
        self.assertIn("outcome=suppressed", logged)
        self.assertNotIn("I want status", logged)

    async def test_snapshot_from_another_call_cannot_authorize_guidance(self):
        other = Call("other", "other-event", b"other", 0, connection_id="other-connection")
        other_state = ObservationState(other.diagnostic_id, 1)
        other_workflow = CallWorkflow(other, other_state)
        await self.off_topic()
        self.sender.release.set()
        self.assertFalse(
            await self.directives.append(Directive.REDIRECT, other_workflow.snapshot)
        )
        self.assertEqual(self.sender.events, [])

    async def test_off_topic_guidance_is_gated_by_consecutive_turns(self):
        self.sender.release.set()
        for number in range(1, 4):
            await self.observe(
                str(number), f"off topic {number}", topic="off_topic",
                consecutive_off_topic_turns=number,
            )
            snapshot = self.workflow.snapshot
            if number < 3:
                self.assertTrue(await self.directives.append(Directive.REDIRECT, snapshot))
                self.assertFalse(await self.directives.append(Directive.CLOSE_OFF_TOPIC, snapshot))
            else:
                self.assertFalse(await self.directives.append(Directive.REDIRECT, snapshot))
                self.assertTrue(await self.directives.append(Directive.CLOSE_OFF_TOPIC, snapshot))
