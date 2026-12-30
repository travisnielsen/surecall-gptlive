import asyncio
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx

from surecall_backend.api.app import create_app
from surecall_backend.backend.table_store import TableStore
from surecall_gateway.call_context import (
    CallContext,
    CallContextBackend,
    CallContextSession,
    CreatedOrder,
    CustomerAddress,
    DuplicateSnapshot,
    OpenOrder,
)
from surecall_gateway.call_control import CallControlState, ControlState
from surecall_gateway.calls import Call
from surecall_gateway.intake import DuplicateResult
from surecall_gateway.mcp_client import McpConnectivityClient
from surecall_gateway.observation_state import ObservationDisposition
from surecall_gateway.order_matcher import OrderMatch, OrderMatcher
from surecall_gateway.semantic import (
    ObservationResult,
    SemanticInferenceError,
    SemanticInterpreter,
    SemanticObservation,
)
from surecall_gateway.spoken_evidence import (
    CLOSE_QUESTION,
    HANDOFF_QUESTION,
    ISSUE_CLARIFICATION,
    NORMAL_GOODBYE,
    OFF_TOPIC_GOODBYE,
    SAFETY_QUESTION,
    TEXT_UPDATES_QUESTION,
    TRANSFER_ANNOUNCEMENT,
    SafetyQuestionEvidence,
    issue_review_prompt,
)
from surecall_gateway.workflow import OperationKind, WorkflowPhase
from surecall_gateway.workflow_actions import WorkflowActions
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

STATUS_LINE = "Report this work order now"

class FixtureInterpreter:
    def __init__(self, responses):
        self.responses = responses
        self.sources = []
        self.batches = []
        self.answer_context = {}

    async def interpret(self, source):
        self.sources.append(source)
        value = self.responses[source.utterance]
        return ObservationResult(source, SemanticObservation.model_validate(value))

    async def interpret_batch(self, sources):
        self.batches.append(sources)
        results = []
        for source in sources:
            results.append(replace(
                await self.interpret(source), **self.answer_context.get(source.utterance, {}),
            ))
        return tuple(results)


class GroundedCheckpointInterpreter:
    def __init__(self, responses):
        self.responses = responses
        self.sources = []
        self.validator = SemanticInterpreter(None, agent_name="fixture", agent_version="1")

    async def interpret(self, source):
        self.sources.append(source)
        value = self.responses[source.utterance]
        return self.validator._validate(source, {
            **value, "turn_id": source.turn_id, "question_event_ids": [],
            "answer_event_ids": list(source.transcript_event_ids) if (
                value.get("review_decision") is not None or value.get("sms_decision") is not None
                or (source.expected_answer == "safety" and value.get("safety") == "no_danger")
            ) else [],
            "close_basis": "explicit" if value.get("close_decision") == "finish" else None,
            "close_evidence": source.utterance if value.get("close_decision") == "finish" else None,
            "consecutive_off_topic_turns": value.get("consecutive_off_topic_turns", 0),
        })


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

    def native_runtime(self, responses, *, provider=None, intake=False):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        self.call.control = CallControlState(self.call)
        first = CallContext(str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.reference_address.return_value = CustomerAddress("100", "Oak Street", "Chicago")
        backend.verify_address.return_value = (True, replace(first, revision=2))
        backend.open_orders.return_value = (OpenOrder("OP-1", "Broken light", "OPEN"),)
        backend.close.return_value = None
        customer = CallContextSession(self.call, backend)
        client = GroundedCheckpointInterpreter(responses)
        kwargs = {
            "on_hazard": self.on_hazard, "on_off_topic_close": self.on_off_topic,
            "on_normal_close": AsyncMock(return_value=False),
        }
        actions = None
        if provider is not None:
            actions = WorkflowActions(
                self.call, provider, "+12045550199", customer,
                announcement_timeout=0.2, provider_timeout=1,
            )
            kwargs = {
                "on_hazard": actions.hazard, "on_off_topic_close": actions.off_topic,
                "on_normal_close": actions.normal_close,
                "on_requested_transfer": actions.requested_transfer,
            }
        runtime = WorkflowRuntime(
            self.call, client, self.send, call_context=customer, automatic_status=True,
            contextual_answers=True, voice_checkpoints=True, event_driven=True, **kwargs,
            automatic_intake=intake, order_matcher=AsyncMock(spec=OrderMatcher) if intake else None,
        )
        if actions is not None:
            actions.runtime = runtime
        return runtime, client, backend

    def native_fragment(self, runtime, text, start, *, caller=True):
        event = {
            "type": (
                "session.input_transcript.delta" if caller else "session.output_transcript.delta"
            ),
            "delta": text, "start_ms": start, "end_ms": start + 10,
        }
        (runtime.feed if caller else runtime.feed_output)(event)

    async def native_delegate(self, runtime, identifier="native-1", offset=1000):
        await runtime.delegation.created({
            "type": "session.delegation.created", "offset_ms": offset,
            "delegation": {"id": identifier, "target": "client"},
        }, AsyncMock())

    async def next_native_event(self, predicate):
        async with asyncio.timeout(2):
            while True:
                event = await self.events.get()
                if predicate(event):
                    return event

    async def test_native_delegation_matches_all_components_once_and_reuses_address(self):
        text = "Status please. one hundred Oak St"
        runtime, client, backend = self.native_runtime({
            text: observation(
                intent="status", issue_description=None,
                street_number=[{"state": "provided", "value": "one hundred",
                                "evidence": "one hundred", "match": "matched"}],
                street_name=[{"state": "provided", "value": "Oak St",
                              "evidence": "Oak St", "match": "matched"}],
            ),
            "Another issue: a broken light": observation(
                intent="new_issue", issue_description="A broken light",
            ),
        })
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, "Status please.", 0)
            self.native_fragment(runtime, "What is the address?", 100, caller=False)
            self.native_fragment(runtime, " one hundred", 4000)
            self.native_fragment(runtime, " Oak", 8000)
            self.native_fragment(runtime, " St", 12000)
            await asyncio.sleep(1.05)
            self.assertEqual(client.sources, [])
            self.assertTrue(self.events.empty())
            await self.native_delegate(runtime)
            address = await self.next_native_event(
                lambda event: "mandatory match" in event.get("content", ""),
            )
            self.assertIsNone(address["delegation_id"])
            self.assertIn("Chicago", address["content"])
            self.assertIn("Never say the city", address["content"])
            await self.next_native_event(lambda event: STATUS_LINE in event.get("content", ""))
            self.assertEqual(len(client.sources), 1)
            self.assertEqual(client.sources[0].utterance, text)
            self.assertEqual(client.sources[0].reference_address.city, "Chicago")
            backend.verify_address.assert_awaited_once()
            self.assertEqual(backend.verify_address.call_args.kwargs, {
                "street_number": "100", "street_name": "Oak Street", "city": "",
            })
            while runtime.workflow.snapshot.phase is not WorkflowPhase.CALL_CLOSE:
                await asyncio.sleep(0)
            self.native_fragment(runtime, "Another issue: a broken light", 15000)
            await self.native_delegate(runtime, "native-2")
            await self.next_native_event(
                lambda event: SAFETY_QUESTION in event.get("content", ""),
            )
            self.assertEqual(len(client.sources), 2)
            backend.verify_address.assert_awaited_once()
            self.assertEqual(runtime.workflow.snapshot.address.city, "")
            await self.native_delegate(runtime, "native-2")
            await asyncio.sleep(0.02)
            self.assertEqual(len(client.sources), 2)
        finally:
            await self.stop(runtime, task)

    async def test_native_reference_never_counts_as_unspoken_or_mismatched_address(self):
        for street in ([], [{"state": "provided", "value": "Different Street",
                             "evidence": "Different Street", "match": "mismatch"}]):
            with self.subTest(street=street):
                self.setUp()
                text = "Status at 100 Different Street"
                runtime, client, backend = self.native_runtime({
                    text: observation(
                        intent="status", issue_description=None,
                        street_number=[{"state": "provided", "value": "100",
                                        "evidence": "100", "match": "matched"}],
                        street_name=street,
                    ),
                })
                task = asyncio.create_task(runtime.run())
                try:
                    self.native_fragment(runtime, text, 0)
                    await self.native_delegate(runtime)
                    await self.next_native_event(
                        lambda event: "Collect missing address" in event.get("content", ""),
                    )
                    backend.verify_address.assert_not_awaited()
                    backend.open_orders.assert_not_awaited()
                    self.assertFalse(runtime.workflow.snapshot.address.ready)
                    self.assertEqual(len(client.sources), 1)
                    self.assertEqual(runtime.workflow.snapshot.address.city, "")
                    while not self.events.empty():
                        self.assertNotIn("Chicago", self.events.get_nowait().get("content", ""))
                finally:
                    await self.stop(runtime, task)

    async def test_native_other_two_component_pairs_verify_without_inferring_the_third(self):
        values = {"street_number": "100", "street_name": "Oak Street", "city": "Chicago"}
        for fields in (("street_number", "city"), ("street_name", "city")):
            with self.subTest(fields=fields):
                self.setUp()
                text = "Status at " + " ".join(values[field] for field in fields)
                facts = {
                    field: [{"state": "provided", "value": values[field],
                             "evidence": values[field], "match": "matched"}]
                    for field in fields
                }
                runtime, client, backend = self.native_runtime({
                    text: observation(intent="status", issue_description=None, **facts),
                })
                task = asyncio.create_task(runtime.run())
                try:
                    self.native_fragment(runtime, text, 0)
                    await self.native_delegate(runtime)
                    await self.next_native_event(
                        lambda event: STATUS_LINE in event.get("content", ""),
                    )
                    backend.verify_address.assert_awaited_once()
                    self.assertEqual(backend.verify_address.call_args.kwargs, {
                        field: values[field] if field in fields else "" for field in values
                    })
                    self.assertEqual(len(client.sources), 1)
                finally:
                    await self.stop(runtime, task)

    async def test_native_checkpoint_includes_fragments_arriving_during_context_fetch(self):
        text = "Status at 100 Oak Street Chicago"
        runtime, client, backend = self.native_runtime({
            text: observation(
                intent="status", issue_description=None,
                street_number=[{"state": "provided", "value": "100",
                                "evidence": "100", "match": "matched"}],
                street_name=[{"state": "provided", "value": "Oak Street",
                              "evidence": "Oak Street", "match": "matched"}],
                city=[{"state": "provided", "value": "Chicago",
                       "evidence": "Chicago", "match": "matched"}],
            ),
        })

        async def reference(*args):
            self.native_fragment(runtime, " Chicago", 100)
            return CustomerAddress("100", "Oak Street", "Chicago")

        backend.reference_address.side_effect = reference
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, "Status at 100 Oak Street", 0)
            await self.native_delegate(runtime)
            await self.next_native_event(lambda event: STATUS_LINE in event.get("content", ""))
            self.assertEqual(len(client.sources), 1)
            self.assertEqual(client.sources[0].utterance, text)
            backend.verify_address.assert_awaited_once()
        finally:
            await self.stop(runtime, task)

    async def test_native_address_correction_revokes_verified_context_before_further_status(self):
        first = "Status at 100 Oak Street"
        correction = "Check again at Pine Street"
        runtime, client, backend = self.native_runtime({
            first: observation(
                intent="status", issue_description=None,
                street_number=[{"state": "provided", "value": "100",
                                "evidence": "100", "match": "matched"}],
                street_name=[{"state": "provided", "value": "Oak Street",
                              "evidence": "Oak Street", "match": "matched"}],
            ),
            correction: observation(
                intent="status", issue_description=None,
                street_name=[{"state": "provided", "value": "Pine Street",
                              "evidence": "Pine Street", "match": "mismatch"}],
            ),
        })
        backend.revoke_address.side_effect = lambda context, *_: replace(
            context, revision=context.revision + 1,
        )
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, first, 0)
            await self.native_delegate(runtime)
            await self.next_native_event(lambda event: STATUS_LINE in event.get("content", ""))
            self.assertIsNotNone(runtime._call_context.verified_address)
            self.native_fragment(runtime, correction, 2000)
            await self.native_delegate(runtime, "native-2", offset=2500)
            async with asyncio.timeout(2):
                while backend.revoke_address.await_count == 0:
                    await asyncio.sleep(0)
            self.assertEqual(len(client.sources), 2)
            self.assertIsNone(runtime._call_context.verified_address)
            self.assertFalse(runtime.workflow.snapshot.address.ready)
            backend.verify_address.assert_awaited_once()
            while not self.events.empty():
                self.assertNotIn(STATUS_LINE, self.events.get_nowait().get("content", ""))
        finally:
            await self.stop(runtime, task)

    async def test_native_relevant_speech_resets_the_model_derived_budget(self):
        runtime, client, _ = self.native_runtime({
            "joke capital": observation(
                intent=None, issue_description=None, topic="off_topic",
                consecutive_off_topic_turns=2,
            ),
            "I need service help": observation(intent=None, issue_description=None),
        })
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, "joke capital", 0)
            await self.native_delegate(runtime)
            await self.next_native_event(
                lambda event: "Politely redirect" in event.get("content", ""),
            )
            self.assertEqual(runtime.workflow.snapshot.off_topic_streak, 2)
            self.native_fragment(runtime, "I need service help", 2000)
            await self.native_delegate(runtime, "native-2", offset=2500)
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.off_topic_streak != 0:
                    await asyncio.sleep(0)
            self.assertEqual(len(client.sources), 2)
            self.assertFalse(self.off_topic.is_set())
        finally:
            await self.stop(runtime, task)

    async def test_native_hazard_event_announces_and_submits_actual_transfer(self):
        provider = AsyncMock()

        async def submit(connection, target, operation):
            await self.call.control.transfer_event(connection, operation, accepted=True)

        provider.submit_transfer.side_effect = submit
        runtime, client, backend = self.native_runtime({
            "Someone is trapped": observation(
                intent=None, issue_description=None, safety="danger",
                safety_evidence="Someone is trapped",
            ),
        }, provider=provider)
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, "Someone is trapped", 0)
            await self.native_delegate(runtime)
            event = await self.next_native_event(
                lambda event: TRANSFER_ANNOUNCEMENT in event.get("content", ""),
            )
            runtime.feed_output({
                "type": "session.thinking.appended", "client_event_id": event["event_id"],
                "end_ms": 100,
            })
            self.native_fragment(runtime, TRANSFER_ANNOUNCEMENT, 200, caller=False)
            async with asyncio.timeout(2):
                while provider.submit_transfer.await_count == 0:
                    await asyncio.sleep(0)
            self.assertEqual(len(client.sources), 1)
            backend.verify_address.assert_not_awaited()
            provider.submit_transfer.assert_awaited_once()
            async with asyncio.timeout(2):
                while self.call.control.state is not ControlState.TRANSFER_ACCEPTED:
                    await asyncio.sleep(0)
        finally:
            await self.stop(runtime, task)

    async def test_native_model_budget_terminates_without_fragment_turn_counting(self):
        provider = AsyncMock()
        text = "joke capital joke"
        runtime, client, _ = self.native_runtime({
            text: observation(
                intent=None, issue_description=None, topic="off_topic",
                consecutive_off_topic_turns=3,
            ),
        }, provider=provider)
        task = asyncio.create_task(runtime.run())
        try:
            for index, fragment in enumerate(("joke", " capital", " joke")):
                self.native_fragment(runtime, fragment, index * 5000)
            await self.native_delegate(runtime)
            event = await self.next_native_event(
                lambda event: OFF_TOPIC_GOODBYE in event.get("content", ""),
            )
            self.assertEqual(event["type"], "session.commentary.append")
            self.assertEqual(event["content"], OFF_TOPIC_GOODBYE)
            runtime.feed_output({
                "type": "session.commentary.appended", "client_event_id": event["event_id"],
                "end_ms": 11000,
            })
            self.native_fragment(runtime, OFF_TOPIC_GOODBYE, 12000, caller=False)
            async with asyncio.timeout(2):
                while provider.hang_up.await_count == 0:
                    await asyncio.sleep(0)
            self.assertEqual(len(client.sources), 1)
            self.assertEqual(runtime.workflow.snapshot.off_topic_streak, 3)
            provider.hang_up.assert_awaited_once_with("connection")
        finally:
            await self.stop(runtime, task)

    async def test_native_status_finish_announces_and_hangs_up_once(self):
        provider = AsyncMock()
        text = "Status at 100 Oak Street"
        runtime, client, _ = self.native_runtime({
            text: observation(
                intent="status", issue_description=None,
                street_number=[{"state": "provided", "value": "100",
                                "evidence": "100", "match": "matched"}],
                street_name=[{"state": "provided", "value": "Oak Street",
                              "evidence": "Oak Street", "match": "matched"}],
            ),
            "Hmm": observation(intent=None, issue_description=None),
            "That other work order. Please end the call": observation(
                # Carried over from requests already handled.
                intent="status", issue_description=None, close_decision="finish",
                order_selection="That other work order",
            ),
        }, provider=provider)
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.next_native_event(lambda event: STATUS_LINE in event.get("content", ""))
            async with asyncio.timeout(2):
                while runtime.workflow.snapshot.phase is not WorkflowPhase.CALL_CLOSE:
                    await asyncio.sleep(0)
            self.native_fragment(runtime, "Hmm", 1400)
            await self.native_delegate(runtime, "native-unclear", offset=1500)
            reask = await self.next_native_event(
                lambda event: event.get("content") == CLOSE_QUESTION,
            )
            self.assertEqual(reask["type"], "session.commentary.append")
            self.native_fragment(runtime, "That other work order. Please end the call", 2000)
            await self.native_delegate(runtime, "native-2", offset=2500)
            event = await self.next_native_event(
                lambda event: NORMAL_GOODBYE in event.get("content", ""),
            )
            runtime.feed_output({
                "type": "session.thinking.appended", "client_event_id": event["event_id"],
                "end_ms": 2500,
            })
            self.native_fragment(runtime, NORMAL_GOODBYE, 3000, caller=False)
            async with asyncio.timeout(2):
                while provider.hang_up.await_count == 0:
                    await asyncio.sleep(0)
            self.assertEqual(len(client.sources), 3)
            provider.hang_up.assert_awaited_once_with("connection")
        finally:
            await self.stop(runtime, task)

    async def test_native_status_followup_retains_current_question_citations_and_context(self):
        first = "Status at 100 Oak Street"
        followup = "Do you know when it was created?"
        reply = "No, thank you"
        runtime, client, _ = self.native_runtime({
            first: observation(
                intent="status", issue_description=None,
                street_number=[{"state": "provided", "value": "100",
                                "evidence": "100", "match": "matched"}],
                street_name=[{"state": "provided", "value": "Oak Street",
                              "evidence": "Oak Street", "match": "matched"}],
            ),
            followup: observation(intent="status", issue_description=None),
        })
        interpret = client.interpret
        closed = asyncio.Event()
        followup_started, release_followup = asyncio.Event(), asyncio.Event()

        async def close(snapshot):
            closed.set()
            return True

        async def interpret_reply(source):
            if source.utterance == followup:
                followup_started.set()
                await release_followup.wait()
            if source.utterance != reply:
                return await interpret(source)
            client.sources.append(source)
            question = source.conversation[-2]
            self.assertEqual(question.text, CLOSE_QUESTION)
            self.assertGreaterEqual(question.workflow_revision, source.request_revision)
            return client.validator._validate(source, {
                **observation(intent=None, issue_description=None, close_decision="finish"),
                "turn_id": source.turn_id, "consecutive_off_topic_turns": 0,
                "question_event_ids": list(question.event_ids),
                "answer_event_ids": list(source.transcript_event_ids),
                "close_basis": "question", "close_evidence": reply,
            })

        client.interpret = interpret_reply
        runtime._on_normal_close = close
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, first, 0)
            await self.native_delegate(runtime)
            await self.next_native_event(lambda event: STATUS_LINE in event.get("content", ""))
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.phase is not WorkflowPhase.CALL_CLOSE:
                    await asyncio.sleep(0)
            self.native_fragment(runtime, CLOSE_QUESTION, 2000, caller=False)
            self.native_fragment(runtime, followup, 3000)
            await self.native_delegate(runtime, "followup", offset=3500)
            await asyncio.wait_for(followup_started.wait(), 1)
            self.native_fragment(runtime, "I'll check that.", 3600, caller=False)
            release_followup.set()
            await self.next_native_event(
                lambda event: "already reported" in event.get("content", "")
            )
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.phase is not WorkflowPhase.CALL_CLOSE:
                    await asyncio.sleep(0)
            self.native_fragment(runtime, CLOSE_QUESTION, 5000, caller=False)
            self.native_fragment(runtime, reply, 6000)
            await self.native_delegate(runtime, "finish", offset=6500)
            await asyncio.wait_for(closed.wait(), 1)
            self.assertEqual(len(client.sources), 3)
            self.assertEqual(client.sources[-1].expected_answer, "close")
            context = client.sources[-1].workflow_context
            self.assertEqual(context.phase, "call_close")
            self.assertEqual(context.last_completed_operation, "status_result_supplied")
            self.assertTrue(context.address_verified)
            self.assertEqual(runtime.workflow.snapshot.phase, WorkflowPhase.FINISHING)
        finally:
            release_followup.set()
            await self.stop(runtime, task)

    async def test_native_delegation_during_goodbye_timeout_defers_hangup(self):
        for outcome in ("pending_danger", "accepted_service"):
            with self.subTest(outcome=outcome):
                self.setUp()
                provider = AsyncMock()
                text = "Status at 100 Oak Street"
                followup = (
                    "Someone is trapped" if outcome == "pending_danger"
                    else "Another issue: broken motor"
                )
                runtime, client, _ = self.native_runtime({
                    text: observation(
                        intent="status", issue_description=None,
                        street_number=[{"state": "provided", "value": "100",
                                        "evidence": "100", "match": "matched"}],
                        street_name=[{"state": "provided", "value": "Oak Street",
                                      "evidence": "Oak Street", "match": "matched"}],
                    ),
                    "Please end the call": observation(
                        intent=None, issue_description=None, close_decision="finish",
                    ),
                    followup: observation(
                        intent=None if outcome == "pending_danger" else "new_issue",
                        issue_description=None if outcome == "pending_danger" else "Broken motor",
                        safety="danger" if outcome == "pending_danger" else "unknown",
                        safety_evidence=followup if outcome == "pending_danger" else None,
                    ),
                }, provider=provider)
                started, release = asyncio.Event(), asyncio.Event()
                interpret = client.interpret

                async def blocked(
                    source, followup=followup, outcome=outcome, interpret=interpret,
                    started=started, release=release,
                ):
                    if followup in source.utterance:
                        started.set()
                        if outcome == "pending_danger":
                            await release.wait()
                    return await interpret(source)

                client.interpret = blocked
                task = asyncio.create_task(runtime.run())
                try:
                    self.native_fragment(runtime, text, 0)
                    await self.native_delegate(runtime)
                    await self.next_native_event(
                        lambda event: STATUS_LINE in event.get("content", "")
                    )
                    async with asyncio.timeout(1):
                        while runtime.workflow.snapshot.phase is not WorkflowPhase.CALL_CLOSE:
                            await asyncio.sleep(0)
                    self.native_fragment(runtime, "Please end the call", 2000)
                    await self.native_delegate(runtime, "native-2", offset=2500)
                    await self.next_native_event(
                        lambda event: NORMAL_GOODBYE in event.get("content", ""),
                    )
                    self.native_fragment(runtime, followup, 3000)
                    await self.native_delegate(runtime, "native-3", offset=3500)
                    await asyncio.wait_for(started.wait(), 1)
                    await asyncio.sleep(0.25)
                    provider.hang_up.assert_not_awaited()
                    if outcome == "pending_danger":
                        release.set()
                        await self.next_native_event(
                            lambda event: TRANSFER_ANNOUNCEMENT in event.get("content", ""),
                        )
                        async with asyncio.timeout(2):
                            while provider.submit_transfer.await_count == 0:
                                await asyncio.sleep(0)
                        provider.hang_up.assert_not_awaited()
                    else:
                        await self.next_native_event(
                            lambda event: SAFETY_QUESTION in event.get("content", ""),
                        )
                        self.assertEqual(runtime.workflow.snapshot.phase, WorkflowPhase.INTAKE)
                finally:
                    release.set()
                    await self.stop(runtime, task)

    async def test_native_successful_checkpoint_recovers_failed_evidence(self):
        text = "Status at 100 Oak Street"
        runtime, client, _ = self.native_runtime({
            text + " please": observation(
                intent="status", issue_description=None,
                street_number=[{"state": "provided", "value": "100",
                                "evidence": "100", "match": "matched"}],
                street_name=[{"state": "provided", "value": "Oak Street",
                              "evidence": "Oak Street", "match": "matched"}],
            ),
        })
        interpret = client.interpret

        async def fail_once(source):
            if source.utterance == text:
                raise SemanticInferenceError("synthetic transient failure")
            return await interpret(source)

        client.interpret = fail_once
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.next_native_event(
                lambda event: "could not complete" in event.get("content", ""),
            )
            self.assertEqual(runtime.workflow.snapshot.disposition, ObservationDisposition.CLARIFY)
            self.native_fragment(runtime, " please", 2000)
            await self.native_delegate(runtime, "native-2", offset=2500)
            await self.next_native_event(lambda event: STATUS_LINE in event.get("content", ""))
            self.assertFalse(runtime.observer.state.pending_clarifications)
        finally:
            await self.stop(runtime, task)

    async def test_native_superseded_failure_does_not_block_successful_checkpoint(self):
        started, release = asyncio.Event(), asyncio.Event()
        runtime, client, _ = self.native_runtime({
            "Status please": observation(intent="status", issue_description=None),
        })
        interpret = client.interpret

        async def late_failure(source):
            if source.utterance == "Status":
                started.set()
                await release.wait()
                raise SemanticInferenceError("synthetic late failure")
            return await interpret(source)

        client.interpret = late_failure
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, "Status", 0)
            await self.native_delegate(runtime)
            await asyncio.wait_for(started.wait(), 1)
            self.native_fragment(runtime, " please", 2000)
            await self.native_delegate(runtime, "native-2", offset=2500)
            async with asyncio.timeout(1):
                while len(runtime.observer.state.turns) != 1:
                    await asyncio.sleep(0)
            release.set()
            async with asyncio.timeout(1):
                while runtime._checkpoint_active:
                    await asyncio.sleep(0)
            self.assertEqual(runtime.workflow.snapshot.disposition, ObservationDisposition.CONTINUE)
            self.assertFalse(runtime.observer.state.pending_clarifications)
        finally:
            release.set()
            await self.stop(runtime, task)

    async def test_native_intake_keeps_all_gates_without_a_second_matcher_inference(self):
        text = "New issue at 100 Oak Street: broken motor"
        runtime, client, backend = self.native_runtime({
            text: observation(
                issue_description="Broken motor",
                street_number=[{"state": "provided", "value": "100",
                                "evidence": "100", "match": "matched"}],
                street_name=[{"state": "provided", "value": "Oak Street",
                              "evidence": "Oak Street", "match": "matched"}],
            ),
            "Nobody is in danger": observation(
                intent=None, issue_description=None, safety="no_danger",
                safety_evidence="Nobody is in danger", duplicate_order_ids=[],
            ),
            "That's correct": observation(
                intent=None, issue_description=None, review_decision="approve",
            ),
            "Yes please": observation(
                intent=None, issue_description=None, sms_decision="accept",
            ),
        }, intake=True)
        backend.open_orders.return_value = ()
        backend.set_issue.side_effect = lambda context, *_: (replace(
            context, revision=context.revision + 1,
        ), 1)
        backend.safety_event.side_effect = lambda context, *_, **__: replace(
            context, revision=context.revision + 1,
        )
        backend.duplicate_snapshot.side_effect = lambda context, *_: (
            replace(context, revision=context.revision + 1), DuplicateSnapshot(str(uuid4()), ()),
        )
        for method in (backend.duplicate_result, backend.review, backend.text_choice):
            method.side_effect = lambda context, *_: replace(
                context, revision=context.revision + 1,
            )
        order_id = "DEMO-" + backend.open.return_value.context_id + "-1"
        backend.create_order.return_value = CreatedOrder(order_id, "OPEN")
        backend.close.return_value = order_id

        async def question(prompt, start):
            event = await self.next_native_event(
                lambda event: prompt in event.get("content", ""),
            )
            runtime.feed_output({
                "type": "session.thinking.appended", "client_event_id": event["event_id"],
                "end_ms": start - 100,
            })
            self.native_fragment(runtime, prompt, start, caller=False)
            runtime.observer.state.native_delegation_received()
            await asyncio.sleep(0.01)

        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await question(SAFETY_QUESTION, 1000)
            backend.create_order.assert_not_awaited()
            self.native_fragment(runtime, "Nobody is in danger", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            await question(issue_review_prompt("Broken motor"), 2000)
            backend.create_order.assert_not_awaited()
            self.native_fragment(runtime, "That's correct", 2200)
            await self.native_delegate(runtime, "native-3", offset=2300)
            await question(TEXT_UPDATES_QUESTION, 3000)
            backend.create_order.assert_not_awaited()
            self.native_fragment(runtime, "Yes please", 3200)
            await self.native_delegate(runtime, "native-4", offset=3300)
            await self.next_native_event(
                lambda event: "work order was created" in event.get("content", "")
            )
            self.assertEqual(len(client.sources), 4)
            runtime._order_matcher.match.assert_not_awaited()
            backend.verify_address.assert_awaited_once()
            backend.safety_event.assert_awaited()
            backend.review.assert_awaited_once()
            backend.text_choice.assert_awaited_once()
            backend.create_order.assert_awaited_once()
        finally:
            await self.stop(runtime, task)

    async def test_native_hazard_delegation_does_not_wait_for_another_inference(self):
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        runtime, client, _ = self.native_runtime({})

        async def interpret(source):
            client.sources.append(source)
            if source.utterance == "Status":
                first_started.set()
                await release_first.wait()
                fields = observation(intent="status", issue_description=None)
            else:
                fields = observation(
                    intent=None, issue_description=None, safety="danger",
                    safety_evidence="Someone is trapped",
                )
            return client.validator._validate(source, {
                **fields, "turn_id": source.turn_id, "question_event_ids": [],
                "close_basis": None, "close_evidence": None, "consecutive_off_topic_turns": 0,
            })

        client.interpret = interpret
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, "Status", 0)
            await self.native_delegate(runtime)
            await asyncio.wait_for(first_started.wait(), 1)
            self.native_fragment(runtime, "Someone is trapped", 100)
            await self.native_delegate(runtime, "native-2")
            await asyncio.wait_for(self.hazard.wait(), 1)
            self.assertFalse(release_first.is_set())
            self.assertEqual(len(client.sources), 2)
        finally:
            release_first.set()
            await self.stop(runtime, task)

    async def test_repeat_delegation_without_new_speech_joins_pending_checkpoint(self):
        release = asyncio.Event()
        runtime, client, _ = self.native_runtime({})

        async def interpret(source):
            client.sources.append(source)
            await release.wait()
            fields = observation(intent="status", issue_description=None)
            return client.validator._validate(source, {
                **fields, "turn_id": source.turn_id, "question_event_ids": [],
                "close_basis": None, "close_evidence": None, "consecutive_off_topic_turns": 0,
            })

        client.interpret = interpret
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, "Status", 0)
            await self.native_delegate(runtime)
            await self.native_delegate(runtime, "native-2")
            release.set()
            event = await self.next_native_event(
                lambda event: "Collect missing address" in event.get("content", ""),
            )
            self.assertEqual(event["delegation_id"], "native-2")
            self.assertEqual(len(client.sources), 1)
        finally:
            release.set()
            await self.stop(runtime, task)

    async def test_off_topic_redirect_logs_state_and_decision_without_caller_speech(self):
        text = "Private caller presence check"
        runtime = self.create_runtime({
            text: observation(intent=None, issue_description=None, topic="off_topic"),
        })
        task = None
        try:
            with self.assertLogs("surecall_gateway", level="DEBUG") as logs:
                task = asyncio.create_task(runtime.run())
                await asyncio.wait_for(self.events.get(), 1)
                self.feed(runtime, text)
                event = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn("Politely redirect", event["content"])
            logged = "\n".join(logs.output)
            self.assertIn(f"Workflow state: call={self.call.diagnostic_id}", logged)
            self.assertIn("phase=resolve_intent", logged)
            self.assertIn("topic=off_topic", logged)
            self.assertIn("off_topic_streak=1", logged)
            self.assertIn("kind=redirect", logged)
            self.assertIn("outcome=sent", logged)
            self.assertNotIn(text, logged)
        finally:
            if task is not None:
                await self.stop(runtime, task)

    async def test_voice_checkpoint_status_and_natural_close_submit_one_real_action(self):
        for answer, context, question, verified in (
            ("No, I think that's good", {"close_basis": "explicit"}, False, True),
            ("No thanks", {"close_basis": "question", "question_event_ids": ("q",),
                           "question_end_ms": 1200}, True, True),
            ("Please end the call", {"close_basis": "explicit"}, False, True),
            ("No", {}, False, True),
            ("No, another light issue", {"close_basis": "question", "question_event_ids": ("q",),
                                        "question_end_ms": 1200}, True, True),
            ("Mismatched address", {}, False, False),
        ):
            with self.subTest(answer=answer):
                self.setUp()
                self.call.greeting_outcome = "matched"
                self.call.trusted_caller_phone = "+12045550100"
                self.call.control = CallControlState(self.call)
                expiry = datetime.now(UTC) + timedelta(minutes=10)
                first = CallContext(str(uuid4()), expiry, 1)
                backend = AsyncMock(spec=CallContextBackend)
                backend.open.return_value = first
                backend.verify_address.return_value = (
                    verified, CallContext(first.context_id, expiry, 2),
                )
                backend.open_orders.return_value = (OpenOrder("OP-1", "Broken light", "OPEN"),)
                customer = CallContextSession(self.call, backend)
                text = "Status at 100 in Chicago"
                client = FixtureInterpreter({
                    text: observation(
                        intent="status", issue_description=None,
                        street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                        city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                    ),
                    answer: observation(
                        intent=(
                            "new_issue" if "another" in answer
                            # Carried over from the request already handled.
                            else "status" if "I think" in answer else None
                        ),
                        issue_description="Another broken light" if "another" in answer else None,
                        close_decision="finish",
                    ),
                })
                client.answer_context[answer] = context
                provider = SimpleNamespace(hang_up=AsyncMock(), submit_transfer=AsyncMock())
                actions = WorkflowActions(
                    self.call, provider, "+12045550100", customer, announcement_timeout=0.5,
                )
                runtime = WorkflowRuntime(
                    self.call, client, self.send, on_hazard=actions.hazard,
                    on_off_topic_close=actions.off_topic, call_context=customer,
                    automatic_status=True, on_normal_close=actions.normal_close,
                    contextual_answers=True, voice_checkpoints=True, settle_seconds=0.01,
                )
                actions.runtime = runtime
                task = asyncio.create_task(runtime.run())
                try:
                    self.feed(runtime, text, start=100)
                    async with asyncio.timeout(1):
                        while not runtime.observer.state.turns:
                            await asyncio.sleep(0)
                    self.assertFalse(runtime.workflow.snapshot.address.ready)
                    backend.open_orders.assert_not_awaited()
                    self.assertFalse(client.batches)
                    await runtime.delegation.created({
                        "delegation": {"target": "client", "id": "status"},
                        "offset_ms": 200,
                    }, None)
                    if not verified:
                        async with asyncio.timeout(1):
                            while True:
                                guidance = await self.events.get()
                                if "could not be verified" in guidance["content"]:
                                    break
                        backend.open_orders.assert_not_awaited()
                        provider.hang_up.assert_not_awaited()
                        self.assertEqual(len(client.batches), 1)
                        continue
                    async with asyncio.timeout(1):
                        while runtime.workflow.snapshot.phase is not WorkflowPhase.CALL_CLOSE:
                            await asyncio.sleep(0)
                    sent = []
                    while not self.events.empty():
                        sent.append(self.events.get_nowait())
                    status = next(
                        event for event in sent if STATUS_LINE in event["content"]
                    )
                    self.assertEqual(status["type"], "session.thinking.append")
                    self.assertIn(CLOSE_QUESTION, status["content"])
                    self.assertEqual(status["delegation_id"], "status")
                    self.assertNotIn("follow-up question yet", status["content"])
                    backend.verify_address.assert_awaited_once()
                    backend.open_orders.assert_awaited_once()
                    if question:
                        runtime.feed_output({
                            "type": "session.output_transcript.delta", "event_id": "q",
                            "delta": "Would you like help with another service request?",
                            "start_ms": 1100, "end_ms": 1200,
                        })
                        self.assertIsNone(runtime.workflow.snapshot.close_question_sequence)
                    self.feed(runtime, answer, start=1300)
                    for identifier in ("finish", "repeat"):
                        await runtime.delegation.created({
                            "delegation": {"target": "client", "id": identifier},
                            "offset_ms": 1400,
                        }, None)
                    if answer in {"No", "No, another light issue"}:
                        async with asyncio.timeout(1):
                            while len(client.batches) < 2 or runtime.observer.routine_pending:
                                await asyncio.sleep(0)
                        if answer == "No":
                            self.assertEqual(
                                runtime.workflow.snapshot.phase, WorkflowPhase.CALL_CLOSE,
                            )
                        else:
                            async with asyncio.timeout(1):
                                while not runtime.workflow.snapshot.intake.description:
                                    await asyncio.sleep(0)
                            self.assertEqual(
                                runtime.workflow.snapshot.intake.description,
                                "Another broken light",
                            )
                            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
                        provider.hang_up.assert_not_awaited()
                        continue
                    async with asyncio.timeout(1):
                        while True:
                            farewell = await self.events.get()
                            if NORMAL_GOODBYE in farewell["content"]:
                                break
                    self.assertEqual(farewell["delegation_id"], "finish")
                    self.assertEqual(farewell["type"], "session.commentary.append")
                    self.assertEqual(farewell["content"], NORMAL_GOODBYE)
                    runtime.feed_output({
                        "type": "session.commentary.appended",
                        "client_event_id": farewell["event_id"], "end_ms": 1500,
                    })
                    runtime.feed_output({
                        "type": "session.output_transcript.delta",
                        "delta": NORMAL_GOODBYE, "start_ms": 1600, "end_ms": 1700,
                    })
                    async with asyncio.timeout(1):
                        while self.call.control.state is not ControlState.HANGUP_SUBMITTED:
                            await asyncio.sleep(0)
                    provider.hang_up.assert_awaited_once_with("connection")
                    self.assertEqual(runtime.terminal_end_ms, 1700)
                    provider.submit_transfer.assert_not_awaited()
                    self.assertEqual(len(client.batches), 2)
                    self.assertEqual(len(client.sources), 4)
                    self.assertEqual(
                        runtime.observer._observer._dispatcher.routine_attempts, 2,
                    )
                    # The spoken status line is the only place the close question is sent.
                    self.assertEqual(
                        [event for event in sent if CLOSE_QUESTION in event["content"]], [status],
                    )
                finally:
                    await self.stop(runtime, task)

    async def test_voice_intake_uses_current_safety_output_without_append_acknowledgment(self):
        initial = "100 Chicago, broken light. No danger"
        answer = "Nobody is hurt"
        client = FixtureInterpreter({
            initial: observation(
                street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                safety="no_danger", safety_evidence="No danger",
            ),
            answer: observation(
                intent=None, issue_description=None, safety="no_danger", safety_evidence=answer,
            ),
        })
        runtime = WorkflowRuntime(
            self.call, client, self.send, on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic, voice_checkpoints=True,
            contextual_answers=True, settle_seconds=0.01,
        )
        task = asyncio.create_task(runtime.run())
        try:
            self.feed(runtime, initial)
            await runtime.delegation.created({
                "delegation": {"target": "client", "id": "intake"}, "offset_ms": 20,
            }, None)
            async with asyncio.timeout(1):
                while not runtime.workflow.snapshot.intake.description:
                    await asyncio.sleep(0)
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
            runtime.feed_output({
                "type": "session.output_transcript.delta", "event_id": "safety-question",
                "delta": SAFETY_QUESTION, "start_ms": 100, "end_ms": 200,
            })
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.safety_question_sequence is None:
                    await asyncio.sleep(0)
            self.feed(runtime, answer, start=300)
            async with asyncio.timeout(1):
                while len(runtime.observer.state.turns) < 2:
                    await asyncio.sleep(0)
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
            await runtime.delegation.created({
                "delegation": {"target": "client", "id": "safety"}, "offset_ms": 320,
            }, None)
            async with asyncio.timeout(1):
                while not runtime.workflow.snapshot.intake.safety_cleared:
                    await asyncio.sleep(0)
            self.assertEqual(runtime.workflow.snapshot.intake.safety_answer_sequence, 300)
        finally:
            await self.stop(runtime, task)

    async def test_policy_danger_preempts_a_delayed_routine_batch(self):
        started, release = asyncio.Event(), asyncio.Event()

        class DelayedInterpreter(FixtureInterpreter):
            async def interpret_batch(self, sources):
                started.set()
                await release.wait()
                return await super().interpret_batch(sources)

        client = DelayedInterpreter({
            "Status 100 Chicago": observation(intent="status", issue_description=None),
            "There is smoke": observation(
                intent=None, issue_description=None, safety="danger", safety_evidence="smoke",
            ),
        })
        runtime = WorkflowRuntime(
            self.call, client, self.send, on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic, voice_checkpoints=True, settle_seconds=0.01,
        )
        task = asyncio.create_task(runtime.run())
        try:
            self.feed(runtime, "Status 100 Chicago")
            await runtime.delegation.created({
                "delegation": {"target": "client", "id": "pending"}, "offset_ms": 20,
            }, None)
            await asyncio.wait_for(started.wait(), 1)
            self.feed(runtime, "There is smoke", start=30)
            await asyncio.wait_for(self.hazard.wait(), 1)
            self.assertFalse(runtime.workflow.snapshot.address.ready)
            self.assertEqual(runtime.workflow.snapshot.disposition, ObservationDisposition.ESCALATE)
        finally:
            release.set()
            await self.stop(runtime, task)

    async def test_three_policy_episodes_close_without_routine_delegation(self):
        client = FixtureInterpreter({
            text: observation(intent=None, issue_description=None, topic="off_topic")
            for text in ("Joke one", "Joke two", "Joke three")
        })
        runtime = WorkflowRuntime(
            self.call, client, self.send, on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic, voice_checkpoints=True, settle_seconds=0.01,
        )
        task = asyncio.create_task(runtime.run())
        try:
            for index, text in enumerate(client.responses, start=1):
                self.feed(runtime, text, start=index * 30)
                async with asyncio.timeout(1):
                    while runtime.workflow.snapshot.off_topic_streak < index:
                        await asyncio.sleep(0)
            await asyncio.wait_for(self.off_topic.wait(), 1)
            self.assertEqual(len(client.sources), 3)
            self.assertEqual(client.batches, [])
        finally:
            await self.stop(runtime, task)

    async def test_reference_same_status_script_needs_application_question_acknowledgment(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, CallContext(first.context_id, expiry, 2))
        backend.open_orders.return_value = (OpenOrder("OP-1", "Broken light", "OPEN"),)
        text = "Status at 100 in Chicago"
        client = FixtureInterpreter({
            text: observation(
                intent="status", issue_description=None,
                street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
            ),
            "No thanks": observation(intent=None, issue_description=None, close_decision="finish"),
        })
        close = AsyncMock()
        runtime = WorkflowRuntime(
            self.call, client, self.send, on_hazard=self.on_hazard,
            on_off_topic_close=self.on_off_topic, settle_seconds=0.01,
            call_context=CallContextSession(self.call, backend),
            automatic_status=True, on_normal_close=close, contextual_answers=True,
        )
        task = asyncio.create_task(runtime.run())
        try:
            self.feed(runtime, text, start=100)
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.phase is not WorkflowPhase.CALL_CLOSE:
                    await asyncio.sleep(0)
            runtime.feed_output({
                "type": "session.output_transcript.delta", "event_id": "q",
                "delta": "Would you like help with another service request?",
                "start_ms": 1100, "end_ms": 1200,
            })
            self.feed(runtime, "No thanks", start=1300)
            async with asyncio.timeout(1):
                while len(runtime.observer.state.turns) < 2:
                    await asyncio.sleep(0)
            self.assertEqual(len(client.sources), 2)
            self.assertEqual(runtime.workflow.snapshot.phase, WorkflowPhase.CALL_CLOSE)
            close.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_close_retries_transient_backend_failure_during_teardown(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = CallContext(
            str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 1
        )
        backend.close.side_effect = [TimeoutError("temporary"), None]
        context = CallContextSession(self.call, backend)
        await context.open()
        runtime = WorkflowRuntime(
            self.call, FixtureInterpreter({}), self.send,
            on_hazard=self.on_hazard, on_off_topic_close=self.on_off_topic,
            call_context=context,
        )
        with self.assertLogs("surecall_gateway.workflow_runtime", level="WARNING"):
            await runtime.close()
        self.assertEqual(backend.close.await_count, 2)

    async def test_close_reports_exhausted_backend_failure(self):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = CallContext(
            str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 1
        )
        backend.close.side_effect = TimeoutError("unavailable")
        context = CallContextSession(self.call, backend)
        await context.open()
        runtime = WorkflowRuntime(
            self.call, FixtureInterpreter({}), self.send,
            on_hazard=self.on_hazard, on_off_topic_close=self.on_off_topic,
            call_context=context,
        )
        with self.assertLogs("surecall_gateway.workflow_runtime", level="ERROR") as captured:
            with self.assertRaises(TimeoutError):
                await runtime.close()
        self.assertIn("remains unconfirmed", captured.output[0])
        self.assertEqual(backend.close.await_count, 2)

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

    async def test_duplicate_issue_reports_matched_order_then_closes(self):
        store = TableStore(FakeTable())
        store.create_caller(
            "12045550100", "TEST-1", "Demo Caller",
            streetNumber="100", streetName="Wacker Drive", municipality="Chicago",
        )
        store.create_operator_order("12045550100", "20000001", "Running slowly", "OPEN")
        store.create_operator_order("12045550100", "20000002", "Lights broken", "OPEN")
        app = create_app(store, authorizer=FakeAuthorizer())
        mcp = McpConnectivityClient(
            "https://backend.example/mcp", "api://backend/.default", Credential(),
            transport=httpx.ASGITransport(app=app),
        )
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        matcher = AsyncMock(spec=OrderMatcher)
        matcher.match.return_value = OrderMatch(outcome="match", matched_order_ids=["20000001"])
        closed = asyncio.Event()

        async def finish(snapshot):
            closed.set()

        text = "100 Chicago elevator slow"
        runtime = WorkflowRuntime(
            self.call,
            FixtureInterpreter({
                text: observation(
                    intent="new_issue", issue_description="Elevator running slowly",
                    street_number=[{"state": "provided", "value": "100", "evidence": "100"}],
                    city=[{"state": "provided", "value": "Chicago", "evidence": "Chicago"}],
                ),
                "Nobody is hurt": observation(
                    intent=None, issue_description=None,
                    safety="no_danger", safety_evidence="Nobody is hurt",
                ),
                "No thanks": observation(
                    intent=None, issue_description=None, close_decision="finish",
                ),
            }),
            self.send, on_hazard=self.on_hazard, on_off_topic_close=self.on_off_topic,
            settle_seconds=0.01, call_context=CallContextSession(
                self.call, CallContextBackend(mcp),
            ),
            order_matcher=matcher, automatic_intake=True, automatic_status=True,
            on_normal_close=finish,
        )

        def output(directive, text, before):
            runtime.feed_output({
                "type": "session.thinking.appended",
                "client_event_id": directive["event_id"], "end_ms": before,
            })
            runtime.feed_output({
                "type": "session.output_transcript.delta", "delta": text,
                "start_ms": before + 100, "end_ms": before + 200,
            })

        task = asyncio.create_task(runtime.run())
        try:
            await asyncio.wait_for(self.events.get(), 1)
            self.feed(runtime, text, start=100)
            safety = await asyncio.wait_for(self.events.get(), 1)
            output(safety, SAFETY_QUESTION, 1000)
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.intake.safety_question_sequence is None:
                    await asyncio.sleep(0)
            self.feed(runtime, "Nobody is hurt", start=1300)
            report = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn("no new one was created", report["content"])
            self.assertIn("2 0 0 0, 0 0 0 1", report["content"])
            closing = await asyncio.wait_for(self.events.get(), 1)
            while CLOSE_QUESTION not in closing["content"]:
                closing = await asyncio.wait_for(self.events.get(), 1)
            output(closing, CLOSE_QUESTION, 2000)
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.close_question_sequence is None:
                    await asyncio.sleep(0)
            self.feed(runtime, "No thanks", start=2300)
            await asyncio.wait_for(closed.wait(), 1)
            self.assertEqual(len(store.list_orders()), 2)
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
            self.assertIn(STATUS_LINE, status["content"])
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
            with self.assertLogs("surecall_gateway.workflow_runtime", level="DEBUG") as logs:
                orders = await runtime.lookup_status(runtime.workflow.snapshot)
            self.assertEqual(orders, (OpenOrder("OP-1", "Broken light", "OPEN"),))
            logged = "\n".join(logs.output)
            self.assertIn(f"Address verification completed: call={self.call.diagnostic_id}", logged)
            self.assertIn("verified=True", logged)
            self.assertIn("order_count=1", logged)
            self.assertIn("Open-order lookup requested", logged)
            for private in ("Wacker", "Chicago", "OP-1", "Broken light", first.context_id):
                self.assertNotIn(private, logged)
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
            with (
                self.assertLogs("surecall_gateway.workflow_runtime", level="DEBUG") as logs,
                self.assertRaises(AddressVerificationFailed),
            ):
                await runtime.lookup_status(runtime.workflow.snapshot)
            backend.open_orders.assert_not_awaited()
            logged = "\n".join(logs.output)
            self.assertIn("verified=False", logged)
            self.assertIn("stage=address error_type=AddressVerificationFailed", logged)
            self.assertNotIn("Open-order lookup requested", logged)
            self.assertNotIn("Chicago", logged)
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
                "OP-1",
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
                        order_selection="the other one",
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
            self.assertIn("Broken light", directive["content"])
            self.assertIn("Stuck door", directive["content"])
            self.assertNotIn("OP-1", directive["content"])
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
            self.assertIn(STATUS_LINE, directive["content"])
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
            self.assertIn(STATUS_LINE, directive["content"])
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
                        order_selection="the other one",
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
            self.assertIn("which one the caller means", choices["content"])
            self.feed(runtime, "OP-2", start=1000)
            selected = await asyncio.wait_for(self.events.get(), 1)
            self.assertIn(STATUS_LINE, selected["content"])
            self.assertIn('"status": "in progress"', selected["content"])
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
            if STATUS_LINE in event["content"]:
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
                self.assertNotIn(STATUS_LINE, self.events.get_nowait()["content"])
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
            self.assertEqual(interpreter.sources[-1].checkpoint, "intent")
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
            self.assertEqual(len(interpreter.sources), 1)
            self.feed(runtime, "No", start=2100)
            next_directive = await asyncio.wait_for(self.events.get(), 1)
            self.assertEqual(interpreter.sources[-1].expected_answer, "safety")
            self.assertEqual(interpreter.sources[-1].checkpoint, "safety")
            self.assertEqual(interpreter.sources[-1].question_sequence, 2000)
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
