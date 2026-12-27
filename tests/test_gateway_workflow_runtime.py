import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx

from surecall_backend.api.app import create_app
from surecall_backend.backend.table_store import TableStore
from surecall_gateway.call_context import (
    CallContext,
    CallContextBackend,
    CallContextSession,
    OpenOrder,
)
from surecall_gateway.call_control import CallControlState, ControlState
from surecall_gateway.calls import Call
from surecall_gateway.intake import DuplicateResult
from surecall_gateway.mcp_client import McpConnectivityClient
from surecall_gateway.observation_state import ObservationDisposition
from surecall_gateway.order_matcher import OrderMatch, OrderMatcher
from surecall_gateway.semantic import ObservationResult, SemanticObservation
from surecall_gateway.spoken_evidence import (
    CLOSE_QUESTION,
    HANDOFF_QUESTION,
    ISSUE_CLARIFICATION,
    SAFETY_QUESTION,
    TEXT_UPDATES_QUESTION,
    TRANSFER_ANNOUNCEMENT,
    SafetyQuestionEvidence,
    issue_review_prompt,
)
from surecall_gateway.workflow import OperationKind, WorkflowPhase
from surecall_gateway.workflow_runtime import (
    AddressVerificationFailed,
    StaleWorkflowResult,
    StatusSelectionRequired,
    WorkflowRuntime,
)
from tests.test_gateway_call_context import Credential
from tests.test_gateway_semantic import observation
from tests.test_gateway_transcript import SyntheticCompletedTurnAssembler
from tests.test_hosted_backend import FakeAuthorizer, FakeTable


class FixtureInterpreter:
    def __init__(self, responses):
        self.responses = responses
        self.sources = []

    async def interpret(self, source):
        self.sources.append(source)
        value = self.responses[source.utterance]
        return ObservationResult(source, SemanticObservation.model_validate(value))


class WorkflowRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.call = Call("handle", "event", b"context", 0, connection_id="connection")
        self.events = asyncio.Queue()
        self.hazard = asyncio.Event()
        self.off_topic = asyncio.Event()

    async def send(self, event, guard):
        if not guard():
            return False
        self.events.put_nowait(event)
        return True

    async def on_hazard(self, snapshot):
        self.assertEqual(snapshot.disposition, ObservationDisposition.ESCALATE)
        self.hazard.set()

    async def on_off_topic(self, snapshot):
        self.assertEqual(snapshot.disposition, ObservationDisposition.CLOSE_OFF_TOPIC)
        self.off_topic.set()

    def create_runtime(self, responses, send=None):
        return WorkflowRuntime(
            self.call,
            FixtureInterpreter(responses),
            self.send if send is None else send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
        )

    def feed(self, runtime, text, start=0):
        observer = runtime.observer._observer
        if not isinstance(observer._assembler, SyntheticCompletedTurnAssembler):
            observer._assembler = SyntheticCompletedTurnAssembler()
        runtime.feed(
            {
                "delta": text,
                "start_ms": start,
                "end_ms": start + 10,
                "boundary_trusted": True,
            }
        )

    async def stop(self, runtime, task):
        task.cancel()
        result = await asyncio.gather(task, return_exceptions=True)
        self.assertIsInstance(result[0], asyncio.CancelledError)
        await runtime.close()

    async def test_multifact_intake_reaches_mandatory_question_without_clearing_it(self):
        text = "100 Wacker in Chicago, broken elevator light"
        value = observation(
            intent="new_issue",
            street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
            city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
            issue_description="broken elevator light",
        )
        runtime = self.create_runtime({text: value})
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            runtime.feed({"delta": text, "start_ms": 100, "end_ms": 110})
            question = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(
                "Before we continue, is anyone trapped, hurt, or otherwise in immediate danger?",
                question["content"],
            )
            self.assertEqual(runtime.workflow.snapshot.phase, WorkflowPhase.INTAKE)
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
            self.assertEqual(runtime.observer.state.turns[0].observation.city[0].value, "Chicago")
            self.assertTrue(runtime.workflow.snapshot.address.ready)
            self.assertEqual(runtime.workflow.snapshot.address.street_number, "100")
        finally:
            await self.stop(runtime, task)

    async def test_inferred_safety_answer_clears_and_later_hazard_preempts(self):
        runtime = self.create_runtime(
            {
                "Broken light": observation(intent="new_issue", issue_description="Broken light"),
                "Nobody is hurt": observation(
                    issue_description=None, safety="no_danger", safety_evidence="Nobody is hurt"
                ),
                "Smoke": observation(
                    issue_description=None, safety="danger", safety_evidence="Smoke"
                ),
            }
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            runtime.feed({"delta": "Broken light", "start_ms": 100, "end_ms": 110})
            safety = await asyncio.wait_for(self.events.get(), 1)
            runtime.feed_output(
                {"type": "session.thinking.appended", "client_event_id": safety["event_id"],
                 "end_ms": 1000}
            )
            runtime.feed_output(
                {"type": "session.output_transcript.delta", "delta": SAFETY_QUESTION,
                 "start_ms": 1100, "end_ms": 1200}
            )
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.safety_question_sequence is None:
                    await asyncio.sleep(0)
            runtime.feed(
                {"delta": "Nobody is hurt", "start_ms": 1300, "end_ms": 1310,
                 "boundary_trusted": True}
            )
            async with asyncio.timeout(1):
                while not runtime.workflow.snapshot.intake.safety_cleared:
                    await asyncio.sleep(0)
            self.assertTrue(runtime.workflow.snapshot.intake.safety_cleared)
            self.assertFalse(task.done())
            runtime.feed({"delta": "Smoke", "start_ms": 1305, "end_ms": 1320})
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
            await asyncio.wait_for(self.hazard.wait(), 1)
        finally:
            await self.stop(runtime, task)

    async def test_late_overlap_requires_a_fresh_safety_question_and_answer(self):
        runtime = self.create_runtime(
            {
                "Broken light": observation(intent="new_issue", issue_description="Broken light"),
                "Nobody is hurt": observation(
                    issue_description=None, safety="no_danger", safety_evidence="Nobody is hurt"
                ),
                "Actually": observation(intent=None, issue_description=None),
                "Some update": observation(intent=None, issue_description=None),
            }
        )
        task = asyncio.create_task(runtime.run())

        async def record_question(event, start):
            runtime.feed_output(
                {"type": "session.thinking.appended", "client_event_id": event["event_id"],
                 "end_ms": start}
            )
            runtime.feed_output(
                {"type": "session.output_transcript.delta", "delta": SAFETY_QUESTION,
                 "start_ms": start + 100, "end_ms": start + 200}
            )
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.safety_question_sequence != start + 200:
                    await asyncio.sleep(0)

        try:
            await asyncio.wait_for(self.events.get(), 1)
            runtime.feed({"delta": "Broken light", "start_ms": 100, "end_ms": 110})
            await record_question(await asyncio.wait_for(self.events.get(), 1), 1000)
            runtime.feed({"delta": "Nobody is hurt", "start_ms": 1300, "end_ms": 1310})
            async with asyncio.timeout(1):
                while not runtime.workflow.snapshot.intake.safety_cleared:
                    await asyncio.sleep(0)
            runtime.feed({"delta": "Some update", "start_ms": 2000, "end_ms": 2010})
            runtime.feed({"delta": "Actually", "start_ms": 1305, "end_ms": 1320})
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
            self.assertIsNone(runtime.workflow.snapshot.intake.safety_question_sequence)
            async with asyncio.timeout(1):
                while True:
                    event = await self.events.get()
                    if SAFETY_QUESTION in event["content"]:
                        break
            await record_question(event, 3000)
            runtime.feed({"delta": "Nobody is hurt", "start_ms": 3300, "end_ms": 3310})
            async with asyncio.timeout(1):
                while not runtime.workflow.snapshot.intake.safety_cleared:
                    await asyncio.sleep(0)
        finally:
            await self.stop(runtime, task)

    async def test_safety_fallback_transfers_without_clearing_inferred_answer(self):
        transfer = AsyncMock()
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Broken light": observation(
                        intent="new_issue", issue_description="Broken light"
                    ),
                    "Nobody is hurt": observation(
                        issue_description=None,
                        safety="no_danger",
                        safety_evidence="Nobody is hurt",
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            on_requested_transfer=transfer,
            settle_seconds=0.01,
            safety_fallback_seconds=0.1,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            runtime.feed({"delta": "Broken light", "start_ms": 100, "end_ms": 110})
            question = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(SAFETY_QUESTION, question["content"])
            runtime.feed({"delta": "Nobody is hurt", "start_ms": 2000, "end_ms": 2010})
            async with asyncio.timeout(1):
                while not transfer.await_count:
                    await asyncio.sleep(0)
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
            self.assertEqual(runtime.workflow.snapshot.phase, WorkflowPhase.TRANSFERRING)
            transfer.assert_awaited_once()
        finally:
            await self.stop(runtime, task)

    async def test_safety_fallback_requires_a_finite_deadline_and_transfer_action(self):
        for seconds, transfer in (
            (0, AsyncMock()),
            (float("inf"), AsyncMock()),
            (float("nan"), AsyncMock()),
            (1, None),
        ):
            with self.subTest(seconds=seconds, transfer=transfer), self.assertRaises(ValueError):
                WorkflowRuntime(
                    self.call,
                    FixtureInterpreter({}),
                    self.send,
                    on_hazard=self.on_hazard,
                    on_off_topic_close=self.on_off_topic,
                    on_requested_transfer=transfer,
                    safety_fallback_seconds=seconds,
                )

    async def test_safety_fallback_is_bounded_when_observation_stalls(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        transfer = AsyncMock()

        class StalledInterpreter(FixtureInterpreter):
            async def interpret(self, source):
                if source.utterance == "Still speaking":
                    entered.set()
                    await release.wait()
                return await super().interpret(source)

        runtime = WorkflowRuntime(
            self.call,
            StalledInterpreter(
                {
                    "Broken light": observation(
                        intent="new_issue", issue_description="Broken light"
                    ),
                    "Still speaking": observation(issue_description=None),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            on_requested_transfer=transfer,
            settle_seconds=0.01,
            safety_fallback_seconds=0.1,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            runtime.feed({"delta": "Broken light", "start_ms": 100, "end_ms": 110})
            await asyncio.wait_for(self.events.get(), 1)
            runtime.feed({"delta": "Still speaking", "start_ms": 2000, "end_ms": 2010})
            await asyncio.wait_for(entered.wait(), 1)
            async with asyncio.timeout(1):
                while not transfer.await_count:
                    await asyncio.sleep(0)
            self.assertEqual(
                runtime.workflow.snapshot.disposition, ObservationDisposition.OBSERVING
            )
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
        finally:
            release.set()
            await self.stop(runtime, task)

    async def test_safety_fallback_invalidates_a_pending_operation(self):
        transfer = AsyncMock()
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Broken light": observation(
                        intent="new_issue", issue_description="Broken light"
                    )
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            on_requested_transfer=transfer,
            settle_seconds=0.01,
            safety_fallback_seconds=0.1,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            runtime.feed({"delta": "Broken light", "start_ms": 100, "end_ms": 110})
            await asyncio.wait_for(self.events.get(), 1)
            operation = await runtime.workflow.track_operation(
                runtime.workflow.snapshot.revision, OperationKind.ADDRESS
            )
            async with asyncio.timeout(1):
                while not transfer.await_count:
                    await asyncio.sleep(0)
            self.assertEqual(runtime.workflow.snapshot.phase, WorkflowPhase.TRANSFERRING)
            with self.assertRaises(ValueError):
                await runtime.workflow.finish_operation(operation)
            transfer.assert_awaited_once()
        finally:
            await self.stop(runtime, task)

    async def test_safety_fallback_does_not_preempt_detected_hazard(self):
        transfer = AsyncMock()
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Broken light": observation(
                        intent="new_issue", issue_description="Broken light"
                    ),
                    "Smoke": observation(
                        issue_description=None, safety="danger", safety_evidence="Smoke"
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            on_requested_transfer=transfer,
            settle_seconds=0.01,
            safety_fallback_seconds=0.1,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            runtime.feed({"delta": "Broken light", "start_ms": 100, "end_ms": 110})
            await asyncio.wait_for(self.events.get(), 1)
            runtime.feed({"delta": "Smoke", "start_ms": 2000, "end_ms": 2010})
            await asyncio.wait_for(self.hazard.wait(), 1)
            await asyncio.sleep(0.15)
            transfer.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_safety_fallback_cancels_after_inferred_clearance(self):
        transfer = AsyncMock()
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Broken light": observation(
                        intent="new_issue", issue_description="Broken light"
                    ),
                    "Nobody is hurt": observation(
                        issue_description=None,
                        safety="no_danger",
                        safety_evidence="Nobody is hurt",
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            on_requested_transfer=transfer,
            settle_seconds=0.01,
            safety_fallback_seconds=0.2,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            runtime.feed({"delta": "Broken light", "start_ms": 100, "end_ms": 110})
            question = await asyncio.wait_for(self.events.get(), 1)
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": question["event_id"],
                    "end_ms": 1000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": SAFETY_QUESTION,
                    "start_ms": 1100,
                    "end_ms": 1200,
                }
            )
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.safety_question_sequence is None:
                    await asyncio.sleep(0)
            runtime.feed({"delta": "Nobody is hurt", "start_ms": 1300, "end_ms": 1310})
            async with asyncio.timeout(1):
                while not runtime.workflow.snapshot.intake.safety_cleared:
                    await asyncio.sleep(0)
            await asyncio.sleep(0.25)
            transfer.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_safety_fallback_does_not_transfer_status_requests(self):
        transfer = AsyncMock()
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {"Status": observation(intent="status", issue_description=None)}
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            on_requested_transfer=transfer,
            settle_seconds=0.01,
            safety_fallback_seconds=0.05,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            runtime.feed({"delta": "Status", "start_ms": 100, "end_ms": 110})
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.phase is not WorkflowPhase.STATUS:
                    await asyncio.sleep(0)
            await asyncio.sleep(0.1)
            transfer.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_review_and_text_choice_follow_correlated_generated_prompts(self):
        runtime = self.create_runtime(
            {
                "Broken light": observation(intent="new_issue", issue_description="Broken light"),
                "Nobody is hurt": observation(
                    issue_description=None, safety="no_danger", safety_evidence="Nobody is hurt"
                ),
                "No changes": observation(issue_description=None, review_decision="approve"),
                "No texts": observation(issue_description=None, sms_decision="decline"),
                "Yes texts": observation(issue_description=None, sms_decision="accept"),
            }
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Broken light", start=100)
            safety = await asyncio.wait_for(self.events.get(), 1)
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": safety["event_id"],
                    "end_ms": 1000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": SAFETY_QUESTION,
                    "start_ms": 1100,
                    "end_ms": 1200,
                }
            )
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.safety_question_sequence is None:
                    await asyncio.sleep(0)
            self.feed(runtime, "Nobody is hurt", start=1300)
            await asyncio.wait_for(self.events.get(), 1)
            async with asyncio.timeout(1):
                while not runtime.workflow.snapshot.intake.safety_cleared:
                    await asyncio.sleep(0)
            await runtime.workflow.record_duplicate(
                runtime.workflow.snapshot.revision, DuplicateResult.CLEAR
            )
            review = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn("Broken light", review["content"])
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": review["event_id"],
                    "end_ms": 2000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": issue_review_prompt("Broken light"),
                    "start_ms": 2100,
                    "end_ms": 2200,
                }
            )
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.review_sequence is None:
                    await asyncio.sleep(0)
            self.feed(runtime, "No changes", start=2300)
            offer = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(TEXT_UPDATES_QUESTION, offer["content"])
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": offer["event_id"],
                    "end_ms": 3000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": TEXT_UPDATES_QUESTION,
                    "start_ms": 3100,
                    "end_ms": 3200,
                }
            )
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.text_offer_sequence is None:
                    await asyncio.sleep(0)
            self.feed(runtime, "No texts", start=3300)
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.text_updates is None:
                    await asyncio.sleep(0)
            self.assertIs(runtime.workflow.snapshot.intake.text_updates, False)
            self.feed(runtime, "Yes texts", start=3400)
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.text_updates is not True:
                    await asyncio.sleep(0)
        finally:
            await self.stop(runtime, task)

    async def test_opt_in_intake_creates_only_after_all_verified_gates(self):
        store = TableStore(FakeTable())
        store.create_caller(
            "12045550100",
            "TEST-1",
            "Demo Caller",
            streetNumber="100",
            streetName="Wacker Drive",
            municipality="Chicago",
        )
        app = create_app(store, authorizer=FakeAuthorizer())
        mcp = McpConnectivityClient(
            "https://backend.example/mcp",
            "api://backend/.default",
            Credential(),
            transport=httpx.ASGITransport(app=app),
        )
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        context = CallContextSession(self.call, CallContextBackend(mcp))
        matcher = AsyncMock(spec=OrderMatcher)
        matcher.match.return_value = OrderMatch(outcome="no_match", matched_order_ids=[])
        text = "100 Chicago broken light"
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    text: observation(
                        intent="new_issue",
                        issue_description="Broken light",
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                    "Nobody is hurt": observation(
                        intent=None,
                        issue_description=None,
                        safety="no_danger",
                        safety_evidence="Nobody is hurt",
                    ),
                    "No changes": observation(
                        intent=None, issue_description=None, review_decision="approve"
                    ),
                    "No texts": observation(
                        intent=None, issue_description=None, sms_decision="decline"
                    ),
                    "Another issue the door sticks": observation(
                        intent="new_issue",
                        issue_description="Door sticks",
                        close_decision="continue",
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
            order_matcher=matcher,
            automatic_intake=True,
            on_normal_close=AsyncMock(),
        )

        def output(directive, text, before):
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": directive["event_id"],
                    "end_ms": before,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": text,
                    "start_ms": before + 100,
                    "end_ms": before + 200,
                }
            )

        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, text, start=100)
            safety = await asyncio.wait_for(self.events.get(), 1)
            output(safety, SAFETY_QUESTION, 1000)
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.safety_question_sequence is None:
                    await asyncio.sleep(0)
            self.assertEqual(store.list_orders(), [])
            self.feed(runtime, "Nobody is hurt", start=1300)
            review = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn("Broken light", review["content"])
            output(review, issue_review_prompt("Broken light"), 2000)
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.review_sequence is None:
                    await asyncio.sleep(0)
            self.assertEqual(store.list_orders(), [])
            self.feed(runtime, "No changes", start=2300)
            offer = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(TEXT_UPDATES_QUESTION, offer["content"])
            output(offer, TEXT_UPDATES_QUESTION, 3000)
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.text_offer_sequence is None:
                    await asyncio.sleep(0)
            self.assertEqual(store.list_orders(), [])
            self.feed(runtime, "No texts", start=3300)
            confirmation = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn("work order was created", confirmation["content"])
            self.assertEqual(len(store.list_orders()), 1)
            closing = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(CLOSE_QUESTION, closing["content"])
            output(closing, CLOSE_QUESTION, 4000)
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.close_question_sequence is None:
                    await asyncio.sleep(0)
            self.feed(runtime, "Another issue the door sticks", start=4300)
            next_question = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(SAFETY_QUESTION, next_question["content"])
            self.assertEqual(runtime.workflow.snapshot.intake.issue_revision, 2)
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
            self.assertEqual(len(store.list_orders()), 1)
        finally:
            await self.stop(runtime, task)

    async def test_closing_question_routes_multifact_followup_to_fresh_issue(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, CallContext(first.context_id, expiry, 2))
        backend.open_orders.return_value = (OpenOrder("OP-1", "Door", "OPEN"),)
        context = CallContextSession(self.call, backend)
        closed = AsyncMock()
        start = "Status 100 Chicago"
        followup = "Also the elevator light is broken"
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    start: observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                    followup: observation(
                        intent="new_issue",
                        issue_description="Elevator light is broken",
                        close_decision="continue",
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
            automatic_status=True,
            on_normal_close=closed,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, start, start=100)
            status = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn('"order_id": "OP-1"', status["content"])
            closing = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(CLOSE_QUESTION, closing["content"])
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": closing["event_id"],
                    "end_ms": 1000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": CLOSE_QUESTION,
                    "start_ms": 1100,
                    "end_ms": 1200,
                }
            )
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.close_question_sequence is None:
                    await asyncio.sleep(0)
            self.feed(runtime, followup, start=1300)
            question = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(SAFETY_QUESTION, question["content"])
            snapshot = runtime.workflow.snapshot
            self.assertEqual(snapshot.phase, WorkflowPhase.INTAKE)
            self.assertEqual(snapshot.intake.description, "Elevator light is broken")
            self.assertFalse(snapshot.intake.safety_cleared)
            self.assertTrue(snapshot.address.ready)
            closed.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_closing_finish_invokes_action_only_after_generated_question(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, CallContext(first.context_id, expiry, 2))
        backend.open_orders.return_value = ()
        context = CallContextSession(self.call, backend)
        closed = asyncio.Event()

        async def finish(snapshot):
            self.assertEqual(snapshot.phase, WorkflowPhase.FINISHING)
            closed.set()

        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                    "No thanks": observation(
                        intent=None, issue_description=None, close_decision="finish"
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
            automatic_status=True,
            on_normal_close=finish,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago", start=100)
            await asyncio.wait_for(self.events.get(), 1)
            closing = await asyncio.wait_for(self.events.get(), 1)
            self.assertFalse(closed.is_set())
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": closing["event_id"],
                    "end_ms": 1000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": CLOSE_QUESTION,
                    "start_ms": 1100,
                    "end_ms": 1200,
                }
            )
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.close_question_sequence is None:
                    await asyncio.sleep(0)
            self.feed(runtime, "No thanks", start=1300)
            await asyncio.wait_for(closed.wait(), 1)
        finally:
            await self.stop(runtime, task)

    async def test_status_route_does_not_ask_new_issue_safety_question(self):
        text = "Status of my work order"
        runtime = self.create_runtime({text: observation(intent="status", issue_description=None)})
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, text)
            status = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn("existing order", status["content"])
            self.assertNotIn("immediate danger", status["content"])
            self.assertEqual(runtime.workflow.snapshot.phase, WorkflowPhase.STATUS)
        finally:
            await self.stop(runtime, task)

    async def test_interrupted_goodbye_preserves_a_new_multifact_request(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, CallContext(first.context_id, expiry, 2))
        backend.open_orders.return_value = ()
        context = CallContextSession(self.call, backend)
        entered, release = asyncio.Event(), asyncio.Event()

        async def interrupted_close(snapshot):
            entered.set()
            await release.wait()
            return False

        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                    "No thanks": observation(
                        intent=None, issue_description=None, close_decision="finish"
                    ),
                    "Wait the elevator door sticks": observation(
                        intent="new_issue", issue_description="Elevator door sticks"
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
            automatic_status=True,
            on_normal_close=interrupted_close,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago", start=100)
            await asyncio.wait_for(self.events.get(), 1)
            question = await asyncio.wait_for(self.events.get(), 1)
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": question["event_id"],
                    "end_ms": 1000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": CLOSE_QUESTION,
                    "start_ms": 1100,
                    "end_ms": 1200,
                }
            )
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.close_question_sequence is None:
                    await asyncio.sleep(0)
            self.feed(runtime, "No thanks", start=1300)
            await asyncio.wait_for(entered.wait(), 1)
            self.feed(runtime, "Wait the elevator door sticks", start=2300)
            release.set()
            safety = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(SAFETY_QUESTION, safety["content"])
            self.assertEqual(runtime.workflow.snapshot.intake.description, "Elevator door sticks")
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
        finally:
            await self.stop(runtime, task)

    async def test_observed_address_change_and_hazard_preempt_context_results(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        verified = CallContext(first.context_id, expiry, 2)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, verified)
        backend.revoke_address.return_value = CallContext(first.context_id, expiry, 3)
        context = CallContextSession(self.call, backend)
        await context.open()
        await context.verify_address(street_number="100", city="Chicago")
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Actually 200": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "200", "evidence": "200"}],
                    ),
                    "Smoke": observation(
                        intent=None,
                        issue_description=None,
                        safety="danger",
                        safety_evidence="Smoke",
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Actually 200")
            await asyncio.wait_for(self.events.get(), 1)
            with self.assertRaises(ValueError):
                await context.open_orders()
            async with asyncio.timeout(1):
                while backend.revoke_address.await_count == 0:
                    await asyncio.sleep(0)
            backend.revoke_address.assert_awaited_once_with(verified, "connection")
            self.feed(runtime, "Smoke", start=20)
            await asyncio.wait_for(self.hazard.wait(), 1)
            with self.assertRaises(ValueError):
                await context.verify_address(street_number="200", city="Chicago")
        finally:
            await self.stop(runtime, task)
            await context.close()

    async def test_verified_status_lookup_is_bound_to_current_call_and_address(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        verified = CallContext(first.context_id, expiry, 2)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, verified)
        backend.open_orders.return_value = (OpenOrder("OP-1", "Broken light", "OPEN"),)
        context = CallContextSession(self.call, backend)
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Status from 100 Wacker, Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status from 100 Wacker, Chicago")
            await asyncio.wait_for(self.events.get(), 1)
            orders = await runtime.lookup_status(runtime.workflow.snapshot)
            self.assertEqual(orders, (OpenOrder("OP-1", "Broken light", "OPEN"),))
            backend.open.assert_awaited_once()
            backend.verify_address.assert_awaited_once_with(
                first, "connection", street_number="100", street_name="", city="Chicago"
            )
            backend.open_orders.assert_awaited_once_with(verified, "connection")
        finally:
            await self.stop(runtime, task)

    async def test_failed_address_verification_never_looks_up_status(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (False, CallContext(first.context_id, expiry, 2))
        context = CallContextSession(self.call, backend)
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    )
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago")
            await asyncio.wait_for(self.events.get(), 1)
            with self.assertRaises(AddressVerificationFailed):
                await runtime.lookup_status(runtime.workflow.snapshot)
            backend.open_orders.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_status_selection_uses_only_unambiguous_bound_order_ids(self):
        examples = (
            ((), None, None),
            ((OpenOrder("OP-1", "Light", "OPEN"),), None, "OP-1"),
            ((OpenOrder("OP-1", "Light", "OPEN"),), "OP-OTHER", "select"),
            (
                (OpenOrder("OP-1", "Light", "OPEN"), OpenOrder("OP-2", "Door", "OPEN")),
                None,
                "select",
            ),
            (
                (OpenOrder("OP-1", "Light", "OPEN"), OpenOrder("OP-2", "Door", "OPEN")),
                "OP-3",
                "select",
            ),
            (
                (OpenOrder("OP-1", "Light", "OPEN"), OpenOrder("op-1", "Door", "OPEN")),
                "OP-1",
                "select",
            ),
            (
                (OpenOrder("OP-1", "Light", "OPEN"), OpenOrder("OP-2", "Door", "OPEN")),
                "op-2",
                "OP-2",
            ),
        )
        for orders, selection, expected in examples:
            with self.subTest(selection=selection, expected=expected):
                call = Call(
                    "handle",
                    "event",
                    b"context",
                    0,
                    connection_id="connection",
                    greeting_outcome="matched",
                    trusted_caller_phone="+12045550100",
                )
                expiry = datetime.now(UTC) + timedelta(minutes=10)
                first = CallContext(str(uuid4()), expiry, 1)
                backend = AsyncMock(spec=CallContextBackend)
                backend.open.return_value = first
                backend.verify_address.return_value = (
                    True,
                    CallContext(first.context_id, expiry, 2),
                )
                backend.open_orders.return_value = orders
                context = CallContextSession(call, backend)
                utterance = f"Status 100 Chicago {selection or ''}".strip()
                runtime = WorkflowRuntime(
                    call,
                    FixtureInterpreter(
                        {
                            utterance: observation(
                                intent="status",
                                issue_description=None,
                                order_selection=selection,
                                street_number=[
                                    {"state": "provided", "value": "100", "evidence": "100"}
                                ],
                                city=[
                                    {"state": "provided", "value": "Chicago", "evidence": "Chicago"}
                                ],
                            )
                        }
                    ),
                    self.send,
                    on_hazard=self.on_hazard,
                    on_off_topic_close=self.on_off_topic,
                    settle_seconds=0.01,
                    call_context=context,
                )
                task = asyncio.create_task(runtime.run())
                try:
                    await asyncio.wait_for(self.events.get(), 1)
                    self.feed(runtime, utterance)
                    await asyncio.wait_for(self.events.get(), 1)
                    if expected == "select":
                        with self.assertRaises(StatusSelectionRequired):
                            await runtime.selected_status(runtime.workflow.snapshot)
                    else:
                        result = await runtime.selected_status(runtime.workflow.snapshot)
                        self.assertEqual(result.order_id if result else None, expected)
                finally:
                    await self.stop(runtime, task)

    async def test_semantic_selection_only_uses_a_unique_current_bound_order(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, CallContext(first.context_id, expiry, 2))
        backend.open_orders.return_value = (
            OpenOrder("OP-1", "Elevator light out", "OPEN"),
            OpenOrder("OP-2", "Door stuck", "IN_PROGRESS"),
        )
        matcher = AsyncMock(spec=OrderMatcher)
        matcher.match.return_value = OrderMatch(outcome="match", matched_order_ids=["OP-1"])
        utterance = "Status 100 Chicago the light"
        context = CallContextSession(self.call, backend)
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    utterance: observation(
                        intent="status",
                        issue_description=None,
                        order_selection="the light",
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
            order_matcher=matcher,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, utterance)
            await asyncio.wait_for(self.events.get(), 1)
            selected = await runtime.selected_status(runtime.workflow.snapshot)
            self.assertEqual(selected.order_id, "OP-1")
            source = matcher.match.await_args.args[0]
            self.assertEqual(source.query, "the light")
            self.assertEqual(source.purpose, "selection")
            matcher.match.return_value = OrderMatch(outcome="ambiguous", matched_order_ids=[])
            with self.assertRaises(StatusSelectionRequired):
                await runtime.selected_status(runtime.workflow.snapshot)
        finally:
            await self.stop(runtime, task)

    async def test_uninterpreted_input_suppresses_inflight_status_result(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        verified = CallContext(first.context_id, expiry, 2)
        lookup_started, release_lookup = asyncio.Event(), asyncio.Event()
        inference_started, release_inference = asyncio.Event(), asyncio.Event()
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, verified)

        async def open_orders(*args):
            lookup_started.set()
            await release_lookup.wait()
            return (OpenOrder("OP-1", "Broken light", "OPEN"),)

        backend.open_orders.side_effect = open_orders

        class PausedInterpreter(FixtureInterpreter):
            async def interpret(self, source):
                if source.utterance == "Wait":
                    inference_started.set()
                    await release_inference.wait()
                return await super().interpret(source)

        context = CallContextSession(self.call, backend)
        runtime = WorkflowRuntime(
            self.call,
            PausedInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                    "Wait": observation(intent=None, issue_description=None),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago")
            await asyncio.wait_for(self.events.get(), 1)
            lookup = asyncio.create_task(runtime.lookup_status(runtime.workflow.snapshot))
            await asyncio.wait_for(lookup_started.wait(), 1)
            self.feed(runtime, "Wait", start=1000)
            await asyncio.wait_for(inference_started.wait(), 1)
            release_lookup.set()
            with self.assertRaises(StaleWorkflowResult):
                await lookup
        finally:
            release_lookup.set()
            release_inference.set()
            await self.stop(runtime, task)

    async def test_status_choices_are_sent_only_after_address_verification(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, CallContext(first.context_id, expiry, 2))
        backend.open_orders.return_value = (
            OpenOrder("OP-1", "Broken light", "OPEN"),
            OpenOrder("OP-2", "Stuck door", "IN_PROGRESS"),
        )
        context = CallContextSession(self.call, backend)
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago")
            await asyncio.wait_for(self.events.get(), 1)
            self.assertTrue(await runtime.present_status(runtime.workflow.snapshot))
            directive = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn("OP-1", directive["content"])
            self.assertIn("OP-2", directive["content"])
            self.assertNotIn("IN_PROGRESS", directive["content"])
            self.assertNotIn("Chicago", directive["content"])
            backend.verify_address.assert_awaited_once()
        finally:
            await self.stop(runtime, task)

    async def test_status_directive_contains_only_the_confirmed_order(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, CallContext(first.context_id, expiry, 2))
        backend.open_orders.return_value = (OpenOrder("OP-1", "Broken light", "OPEN"),)
        context = CallContextSession(self.call, backend)
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago")
            await asyncio.wait_for(self.events.get(), 1)
            self.assertTrue(await runtime.present_status(runtime.workflow.snapshot))
            directive = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn('"order_id": "OP-1"', directive["content"])
            self.assertIn('"status": "OPEN"', directive["content"])
            self.assertNotIn("Chicago", directive["content"])
        finally:
            await self.stop(runtime, task)

    async def test_opt_in_status_driver_verifies_then_presents_confirmed_status(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, CallContext(first.context_id, expiry, 2))
        backend.open_orders.return_value = (OpenOrder("OP-1", "Broken light", "OPEN"),)
        context = CallContextSession(self.call, backend)
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
            automatic_status=True,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago")
            directive = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn('"order_id": "OP-1"', directive["content"])
            self.assertIn('"status": "OPEN"', directive["content"])
            self.assertNotIn("Chicago", directive["content"])
            backend.verify_address.assert_awaited_once()
            backend.open_orders.assert_awaited_once()
        finally:
            await self.stop(runtime, task)

    async def test_opt_in_status_driver_does_not_disclose_a_mismatched_address(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (False, CallContext(first.context_id, expiry, 2))
        context = CallContextSession(self.call, backend)
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
            automatic_status=True,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago")
            directive = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn("could not be verified", directive["content"])
            backend.open_orders.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_failed_address_offers_handoff_without_loading_orders(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (False, CallContext(first.context_id, expiry, 2))
        context = CallContextSession(self.call, backend)
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
            automatic_status=True,
            on_requested_transfer=AsyncMock(),
            on_normal_close=AsyncMock(),
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago", start=100)
            directive = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(HANDOFF_QUESTION, directive["content"])
            backend.open_orders.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_unmatched_caller_handoff_requires_correlated_question_and_answer(self):
        for answer, decision, action_name in (
            ("Yes please", "continue", "transfer"),
            ("No thanks", "finish", "close"),
        ):
            with self.subTest(answer=answer):
                transfer = AsyncMock()
                close = AsyncMock()
                runtime = WorkflowRuntime(
                    self.call,
                    FixtureInterpreter(
                        {
                            answer: observation(
                                intent=None, issue_description=None, close_decision=decision
                            ),
                        }
                    ),
                    self.send,
                    on_hazard=self.on_hazard,
                    on_off_topic_close=self.on_off_topic,
                    settle_seconds=0.01,
                    contextual_answers=True,
                    unmatched_handoff=True,
                    on_requested_transfer=transfer,
                    on_normal_close=close,
                )
                task = asyncio.create_task(runtime.run())
                try:
                    offer = await asyncio.wait_for(self.events.get(), 1)
                    self.assertIn(HANDOFF_QUESTION, offer["content"])
                    runtime.feed_output(
                        {
                            "type": "session.thinking.appended",
                            "client_event_id": offer["event_id"],
                            "end_ms": 1000,
                        }
                    )
                    runtime.feed_output(
                        {
                            "type": "session.output_transcript.delta",
                            "delta": HANDOFF_QUESTION,
                            "start_ms": 1100,
                            "end_ms": 1200,
                        }
                    )
                    async with asyncio.timeout(1):
                        while runtime.workflow.snapshot.handoff_question_sequence is None:
                            await asyncio.sleep(0)
                    transfer.assert_not_awaited()
                    close.assert_not_awaited()
                    self.feed(runtime, answer, start=1300)
                    async with asyncio.timeout(1):
                        while not (transfer.await_count or close.await_count):
                            await asyncio.sleep(0)
                    self.assertEqual(transfer.await_count, int(action_name == "transfer"))
                    self.assertEqual(close.await_count, int(action_name == "close"))
                finally:
                    await self.stop(runtime, task)

    async def test_inferred_handoff_answer_can_request_transfer(self):
        transfer = AsyncMock()
        close = AsyncMock()
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Yes please": observation(
                        intent=None, issue_description=None, close_decision="continue"
                    ),
                    "Smoke": observation(
                        issue_description=None, safety="danger", safety_evidence="Smoke"
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            contextual_answers=True,
            unmatched_handoff=True,
            on_requested_transfer=transfer,
            on_normal_close=close,
        )
        task = asyncio.create_task(runtime.run())
        try:
            offer = await asyncio.wait_for(self.events.get(), 1)
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": offer["event_id"],
                    "end_ms": 1000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": HANDOFF_QUESTION,
                    "start_ms": 1100,
                    "end_ms": 1200,
                }
            )
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.handoff_question_sequence is None:
                    await asyncio.sleep(0)
            runtime.feed({"delta": "Yes please", "start_ms": 1300, "end_ms": 1310})
            async with asyncio.timeout(1):
                while not transfer.await_count:
                    await asyncio.sleep(0)
            transfer.assert_awaited_once()
            close.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_opt_in_status_driver_suppresses_result_after_hazard(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, CallContext(first.context_id, expiry, 2))
        entered, release = asyncio.Event(), asyncio.Event()

        async def open_orders(*args):
            entered.set()
            await release.wait()
            return (OpenOrder("OP-1", "Broken light", "OPEN"),)

        backend.open_orders.side_effect = open_orders
        context = CallContextSession(self.call, backend)
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                    "Smoke": observation(
                        intent=None,
                        issue_description=None,
                        safety="danger",
                        safety_evidence="Smoke",
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
            automatic_status=True,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago")
            await asyncio.wait_for(entered.wait(), 1)
            self.feed(runtime, "Smoke", start=1000)
            await asyncio.wait_for(self.hazard.wait(), 1)
            release.set()
            await asyncio.sleep(0)
            self.assertTrue(self.events.empty())
        finally:
            release.set()
            await self.stop(runtime, task)

    async def test_opt_in_status_driver_rechecks_a_multiple_order_selection(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.side_effect = [
            (True, CallContext(first.context_id, expiry, 2)),
            (True, CallContext(first.context_id, expiry, 3)),
        ]
        backend.open_orders.return_value = (
            OpenOrder("OP-1", "Broken light", "OPEN"),
            OpenOrder("OP-2", "Stuck door", "IN_PROGRESS"),
        )
        context = CallContextSession(self.call, backend)
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                    "OP-2": observation(
                        intent=None, issue_description=None, order_selection="OP-2"
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
            automatic_status=True,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago")
            choices = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn("which order number", choices["content"])
            self.feed(runtime, "OP-2", start=1000)
            selected = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn('"order_id": "OP-2"', selected["content"])
            self.assertIn('"status": "IN_PROGRESS"', selected["content"])
            self.assertNotIn("OP-1", selected["content"])
            self.assertEqual(backend.open_orders.await_count, 2)
        finally:
            await self.stop(runtime, task)

    async def test_new_input_suppresses_status_waiting_on_the_send_lock(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, CallContext(first.context_id, expiry, 2))
        backend.open_orders.return_value = (OpenOrder("OP-1", "Broken light", "OPEN"),)
        context = CallContextSession(self.call, backend)
        sending, release = asyncio.Event(), asyncio.Event()

        async def send(event, guard):
            if "Treat the following JSON" in event["content"]:
                sending.set()
                await release.wait()
            return await self.send(event, guard)

        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                    "Wait": observation(intent=None, issue_description=None),
                }
            ),
            send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago")
            await asyncio.wait_for(self.events.get(), 1)
            presentation = asyncio.create_task(runtime.present_status(runtime.workflow.snapshot))
            await asyncio.wait_for(sending.wait(), 1)
            self.feed(runtime, "Wait", start=1000)
            release.set()
            self.assertFalse(await presentation)
            while not self.events.empty():
                self.assertNotIn("Treat the following JSON", self.events.get_nowait()["content"])
        finally:
            release.set()
            await self.stop(runtime, task)

    async def test_new_input_during_verification_revokes_the_stale_result(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        verified = CallContext(first.context_id, expiry, 2)
        verify_started, release_verify = asyncio.Event(), asyncio.Event()
        inference_started, release_inference = asyncio.Event(), asyncio.Event()
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.revoke_address.return_value = CallContext(first.context_id, expiry, 3)

        async def verify(*args, **kwargs):
            verify_started.set()
            await release_verify.wait()
            return True, verified

        backend.verify_address.side_effect = verify

        class PausedInterpreter(FixtureInterpreter):
            async def interpret(self, source):
                if source.utterance == "Wait":
                    inference_started.set()
                    await release_inference.wait()
                return await super().interpret(source)

        context = CallContextSession(self.call, backend)
        runtime = WorkflowRuntime(
            self.call,
            PausedInterpreter(
                {
                    "Status 100 Chicago": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                    "Wait": observation(intent=None, issue_description=None),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Status 100 Chicago")
            await asyncio.wait_for(self.events.get(), 1)
            lookup = asyncio.create_task(runtime.lookup_status(runtime.workflow.snapshot))
            await asyncio.wait_for(verify_started.wait(), 1)
            self.feed(runtime, "Wait", start=1000)
            await asyncio.wait_for(inference_started.wait(), 1)
            release_verify.set()
            with self.assertRaises(StaleWorkflowResult):
                await lookup
            async with asyncio.timeout(1):
                while backend.revoke_address.await_count == 0:
                    await asyncio.sleep(0)
            backend.revoke_address.assert_awaited_once_with(verified, "connection")
            backend.open_orders.assert_not_awaited()
        finally:
            release_verify.set()
            release_inference.set()
            await self.stop(runtime, task)

    async def test_runtime_rejects_another_calls_context(self):
        other = Call(
            "other",
            "event-2",
            b"other",
            0,
            connection_id="other-connection",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        context = CallContextSession(other, AsyncMock(spec=CallContextBackend))
        with self.assertRaises(ValueError):
            WorkflowRuntime(
                self.call,
                FixtureInterpreter({}),
                self.send,
                on_hazard=self.on_hazard,
                on_off_topic_close=self.on_off_topic,
                call_context=context,
            )
        await context.close()

    async def test_runtime_closes_its_bound_backend_context(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        context_record = CallContext(str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = context_record
        context = CallContextSession(self.call, backend)
        await context.open()
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter({}),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            call_context=context,
        )
        task = asyncio.create_task(runtime.run())
        await asyncio.wait_for(self.events.get(), 1)
        await self.stop(runtime, task)
        backend.close.assert_awaited_once_with(context_record.context_id, "connection")
        self.assertFalse(context.belongs_to(self.call))

    async def test_failed_address_revocation_does_not_cancel_hazard_callback(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        verified = CallContext(first.context_id, expiry, 2)
        entered, release, failed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, verified)

        async def revoke(*args):
            entered.set()
            await release.wait()
            failed.set()
            raise TimeoutError()

        backend.revoke_address.side_effect = revoke
        context = CallContextSession(self.call, backend)
        await context.open()
        await context.verify_address(street_number="100", city="Chicago")
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Actually 200": observation(
                        intent="status",
                        issue_description=None,
                        street_number=[{"state": "provided", "value": "200", "evidence": "200"}],
                    ),
                    "Smoke": observation(
                        intent=None,
                        issue_description=None,
                        safety="danger",
                        safety_evidence="Smoke",
                    ),
                }
            ),
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            call_context=context,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Actually 200")
            await asyncio.wait_for(entered.wait(), 1)
            self.feed(runtime, "Smoke", start=1000)
            await asyncio.wait_for(self.hazard.wait(), 1)
            with self.assertLogs("surecall_gateway.workflow_runtime", level="WARNING"):
                release.set()
                await asyncio.wait_for(failed.wait(), 1)
                await asyncio.sleep(0)
            self.assertFalse(task.done())
            with self.assertRaises(ValueError):
                await context.open_orders()
        finally:
            release.set()
            await self.stop(runtime, task)
            await context.close()

    async def test_transfer_follows_correlated_generated_announcement(self):
        control = CallControlState(self.call)
        transferred = asyncio.Event()
        outcomes = []
        runtime = None

        async def submit(connection, operation):
            outcomes.append(await control.transfer_event(connection, operation, accepted=True))
            transferred.set()

        async def on_hazard(snapshot):
            outcomes.append(
                await control.transfer(
                    lambda: runtime.announce_transfer(snapshot, timeout=1), submit, timeout=1
                )
            )

        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Smoke": observation(
                        intent=None,
                        issue_description=None,
                        safety="danger",
                        safety_evidence="Smoke",
                    )
                }
            ),
            self.send,
            on_hazard=on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Smoke")
            directive = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(TRANSFER_ANNOUNCEMENT, directive["content"])
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": "unrelated",
                    "end_ms": 1000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": TRANSFER_ANNOUNCEMENT,
                    "start_ms": 1100,
                    "end_ms": 1200,
                }
            )
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(transferred.wait(), 0.02)
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": directive["event_id"],
                    "end_ms": 2000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": TRANSFER_ANNOUNCEMENT,
                    "start_ms": 2100,
                    "end_ms": 2200,
                }
            )
            await asyncio.wait_for(transferred.wait(), 1)
            while len(outcomes) < 2:
                await asyncio.sleep(0)
            self.assertEqual(outcomes, [True, ControlState.TRANSFER_ACCEPTED])
        finally:
            await self.stop(runtime, task)

    async def test_transfer_is_not_submitted_without_announcement_evidence(self):
        control = CallControlState(self.call)
        finished = asyncio.Event()
        submitted = []
        errors = []
        runtime = None

        async def submit(connection, operation):
            submitted.append((connection, operation))

        async def on_hazard(snapshot):
            try:
                await control.transfer(
                    lambda: runtime.announce_transfer(snapshot, timeout=0.03), submit, timeout=0.1
                )
            except TimeoutError as exc:
                errors.append(exc)
            finally:
                finished.set()

        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter(
                {
                    "Smoke": observation(
                        intent=None,
                        issue_description=None,
                        safety="danger",
                        safety_evidence="Smoke",
                    )
                }
            ),
            self.send,
            on_hazard=on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Smoke")
            directive = await asyncio.wait_for(self.events.get(), 1)
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": directive["event_id"],
                    "end_ms": 1000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": "Please hold.",
                    "start_ms": 1100,
                    "end_ms": 1200,
                }
            )
            await asyncio.wait_for(finished.wait(), 1)
            self.assertEqual(len(errors), 1)
            self.assertEqual(submitted, [])
            self.assertEqual(control.state, ControlState.TRANSFER_FAILED)
        finally:
            await self.stop(runtime, task)

    async def test_internal_question_recording_does_not_repeat_the_same_prompt(self):
        text = "Broken elevator light"
        runtime = self.create_runtime({text: observation(intent="new_issue")})
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, text)
            await asyncio.wait_for(self.events.get(), 1)
            tracker = SafetyQuestionEvidence(self.call.diagnostic_id)
            tracker.arm(1, after_ms=1000)
            evidence = tracker.feed(
                {
                    "type": "session.output_transcript.delta",
                    "delta": SAFETY_QUESTION,
                    "start_ms": 1100,
                    "end_ms": 2000,
                }
            )
            self.assertIsNotNone(evidence)
            await runtime.workflow.record_safety_question(
                runtime.workflow.snapshot.revision, evidence
            )
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(self.events.get(), 0.02)
        finally:
            await self.stop(runtime, task)

    async def test_unclear_safety_answers_repeat_question_and_remain_blocked(self):
        runtime = self.create_runtime(
            {
                "Broken light": observation(intent="new_issue"),
                "I'm not sure": observation(issue_description=None),
                "I don't know": observation(issue_description=None),
            }
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Broken light")
            for index, answer in enumerate(("I'm not sure", "I don't know")):
                question = await asyncio.wait_for(self.events.get(), 1)
                self.assertIn(SAFETY_QUESTION, question["content"])
                start = 1000 + index * 3000
                runtime.feed_output(
                    {
                        "type": "session.thinking.appended",
                        "client_event_id": question["event_id"],
                        "end_ms": start,
                    }
                )
                runtime.feed_output(
                    {
                        "type": "session.output_transcript.delta",
                        "delta": SAFETY_QUESTION,
                        "start_ms": start + 100,
                        "end_ms": start + 1000,
                    }
                )
                self.feed(runtime, answer, start=start + 1100)
            question = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(SAFETY_QUESTION, question["content"])
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
            self.assertEqual(runtime.workflow.snapshot.phase, WorkflowPhase.INTAKE)
        finally:
            await self.stop(runtime, task)

    async def test_changed_issue_forces_clarification_and_invalidates_safety(self):
        runtime = self.create_runtime(
            {
                "Broken light": observation(intent="new_issue", issue_description="Broken light"),
                "Actually the door": observation(
                    intent="new_issue", issue_description="Broken door"
                ),
            }
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Broken light")
            await asyncio.wait_for(self.events.get(), 1)
            tracker = SafetyQuestionEvidence(self.call.diagnostic_id)
            tracker.arm(1, after_ms=1000)
            evidence = tracker.feed(
                {
                    "type": "session.output_transcript.delta",
                    "delta": SAFETY_QUESTION,
                    "start_ms": 1100,
                    "end_ms": 2000,
                }
            )
            self.assertIsNotNone(evidence)
            await runtime.workflow.record_safety_question(
                runtime.workflow.snapshot.revision, evidence
            )
            self.feed(runtime, "Actually the door", start=2100)
            directive = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn("clarif", directive["content"].lower())
            self.assertEqual(runtime.workflow.snapshot.intake.issue_revision, 2)
            self.assertIsNone(runtime.workflow.snapshot.intake.safety_question_sequence)
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
        finally:
            await self.stop(runtime, task)

    async def test_issue_clarification_requires_correlated_prompt_before_replacing_draft(self):
        runtime = self.create_runtime(
            {
                "Broken light": observation(intent="new_issue", issue_description="Broken light"),
                "Actually the door": observation(
                    intent="new_issue", issue_description="Broken door"
                ),
                "The door is stuck": observation(
                    intent=None, issue_description="The door is stuck"
                ),
                "The elevator door is stuck": observation(
                    intent=None, issue_description="The elevator door is stuck"
                ),
            }
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Broken light")
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Actually the door", start=1000)
            first = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(ISSUE_CLARIFICATION, first["content"])

            self.feed(runtime, "The door is stuck", start=2000)
            second = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(ISSUE_CLARIFICATION, second["content"])
            self.assertEqual(runtime.workflow.snapshot.intake.description, "Broken light")
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": first["event_id"],
                    "end_ms": 2100,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": second["event_id"],
                    "end_ms": 2200,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": ISSUE_CLARIFICATION,
                    "start_ms": 2300,
                    "end_ms": 2400,
                }
            )
            async with asyncio.timeout(1):
                while runtime._clarification_after_ms is None:
                    await asyncio.sleep(0)
            self.feed(runtime, "The elevator door is stuck", start=2500)
            safety = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(SAFETY_QUESTION, safety["content"])
            self.assertEqual(
                runtime.workflow.snapshot.intake.description, "The elevator door is stuck"
            )
            self.assertEqual(runtime.workflow.snapshot.intake.issue_revision, 3)
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
        finally:
            await self.stop(runtime, task)

    async def test_optional_contextual_hint_still_requires_question_timeline(self):
        interpreter = FixtureInterpreter(
            {
                "Broken light": observation(intent="new_issue"),
                "No": observation(safety="no_danger", safety_evidence="No", issue_description=None),
            }
        )
        runtime = WorkflowRuntime(
            self.call,
            interpreter,
            self.send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
            contextual_answers=True,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Broken light")
            question = await asyncio.wait_for(self.events.get(), 1)
            self.assertEqual(interpreter.sources[-1].expected_answer, "intent")
            change = runtime.workflow.snapshot.change_number
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": "unrelated",
                    "end_ms": 1000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": question["event_id"],
                    "end_ms": 1000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": SAFETY_QUESTION,
                    "start_ms": 1100,
                    "end_ms": 2000,
                }
            )
            await asyncio.wait_for(runtime.observer.state.wait_for_change(change), 1)
            self.assertEqual(runtime.workflow.snapshot.intake.safety_question_sequence, 2000)
            self.feed(runtime, "No", start=2100)
            next_directive = await asyncio.wait_for(self.events.get(), 1)
            self.assertEqual(interpreter.sources[-1].expected_answer, "safety")
            self.assertTrue(runtime.workflow.snapshot.intake.safety_cleared)
            self.assertIn("Collect missing issue and address", next_directive["content"])
        finally:
            await self.stop(runtime, task)

    async def test_answer_without_correlated_question_output_does_not_clear_safety(self):
        runtime = self.create_runtime(
            {
                "Broken light": observation(intent="new_issue"),
                "No": observation(safety="no_danger", safety_evidence="No", issue_description=None),
            }
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "Broken light")
            first_question = await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, "No", start=2100)
            next_question = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(SAFETY_QUESTION, next_question["content"])
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": first_question["event_id"],
                    "end_ms": 1000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": SAFETY_QUESTION,
                    "start_ms": 1100,
                    "end_ms": 2000,
                }
            )
            change = runtime.workflow.snapshot.change_number
            runtime.feed_output(
                {
                    "type": "session.thinking.appended",
                    "client_event_id": next_question["event_id"],
                    "end_ms": 3000,
                }
            )
            runtime.feed_output(
                {
                    "type": "session.output_transcript.delta",
                    "delta": SAFETY_QUESTION,
                    "start_ms": 3100,
                    "end_ms": 4000,
                }
            )
            await asyncio.wait_for(runtime.observer.state.wait_for_change(change), 1)
            self.assertEqual(runtime.workflow.snapshot.intake.safety_question_sequence, 4000)
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
        finally:
            await self.stop(runtime, task)

    async def test_ambiguous_intent_repeats_prompt_after_caller_turn(self):
        text = "I'm not sure"
        runtime = self.create_runtime({text: observation(intent=None, issue_description=None)})
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, text)
            prompt = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn("new service issue", prompt["content"])
            self.assertEqual(runtime.workflow.snapshot.phase, WorkflowPhase.RESOLVE_INTENT)
        finally:
            await self.stop(runtime, task)

    async def test_three_consecutive_off_topic_turns_invoke_close_callback(self):
        responses = {
            text: observation(topic="off_topic", intent=None, issue_description=None)
            for text in ("One", "Two", "Three")
        }
        runtime = self.create_runtime(responses)
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            for index, text in enumerate(responses):
                runtime.feed(
                    {"delta": text, "start_ms": index * 2000, "end_ms": index * 2000 + 10}
                )
                if index < 2:
                    redirect = await asyncio.wait_for(self.events.get(), 1)
                    self.assertIn("redirect", redirect["content"].lower())
            await asyncio.wait_for(self.off_topic.wait(), 1)
        finally:
            await self.stop(runtime, task)
        self.assertEqual(runtime.observer.state.turns, ())

    async def test_inferred_off_topic_streak_resets_for_relevant_input_and_ignores_replay(self):
        responses = {
            text: observation(topic=topic, intent=None, issue_description=None)
            for text, topic in (
                ("One", "off_topic"),
                ("Service", "relevant"),
                ("Two", "off_topic"),
                ("Three", "off_topic"),
                ("Four", "off_topic"),
            )
        }
        runtime = self.create_runtime(responses)
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            for index, (text, expected) in enumerate(
                (("One", 1), ("Service", 0), ("Two", 1), ("Three", 2), ("Four", 3))
            ):
                event = {
                    "event_id": f"input-{index}",
                    "delta": text,
                    "start_ms": index * 2000,
                    "end_ms": index * 2000 + 10,
                }
                runtime.feed(event)
                runtime.feed(event)
                async with asyncio.timeout(1):
                    while runtime.observer.state.off_topic_streak != expected:
                        await asyncio.sleep(0)
                if expected < 3:
                    self.assertFalse(self.off_topic.is_set())
            await asyncio.wait_for(self.off_topic.wait(), 1)
        finally:
            await self.stop(runtime, task)

    async def test_hazard_callback_is_not_blocked_by_queued_routine_guidance(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocked_send(event, guard):
            started.set()
            await release.wait()
            return await self.send(event, guard)

        runtime = self.create_runtime(
            {"Smoke": observation(safety="danger", safety_evidence="Smoke")},
            blocked_send,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(started.wait(), 1)
            self.feed(runtime, "Smoke")
            await asyncio.wait_for(self.hazard.wait(), 1)
            release.set()
            await asyncio.sleep(0)
            self.assertTrue(self.events.empty())
        finally:
            release.set()
            await self.stop(runtime, task)

    async def test_new_uninterpreted_input_suppresses_queued_routine_guidance(self):
        send_started, release_send = asyncio.Event(), asyncio.Event()
        inference_started, release_inference = asyncio.Event(), asyncio.Event()

        async def blocked_send(event, guard):
            send_started.set()
            await release_send.wait()
            return await self.send(event, guard)

        class PausedInterpreter(FixtureInterpreter):
            async def interpret(self, source):
                inference_started.set()
                await release_inference.wait()
                return await super().interpret(source)

        runtime = WorkflowRuntime(
            self.call,
            PausedInterpreter({"Status": observation(intent="status", issue_description=None)}),
            blocked_send,
            on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01,
        )
        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(send_started.wait(), 1)
            self.feed(runtime, "Status")
            await asyncio.wait_for(inference_started.wait(), 1)
            release_send.set()
            await asyncio.sleep(0)
            self.assertTrue(self.events.empty())
            self.assertEqual(
                runtime.workflow.snapshot.disposition, ObservationDisposition.OBSERVING
            )
            release_inference.set()
            directive = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn("existing order", directive["content"])
        finally:
            release_send.set()
            release_inference.set()
            await self.stop(runtime, task)
