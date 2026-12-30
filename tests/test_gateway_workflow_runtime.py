import asyncio
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

from gateway.call_context import (
    CallContext,
    CallContextBackend,
    CallContextSession,
    CreatedOrder,
    CustomerAddress,
    DuplicateSnapshot,
    OpenOrder,
)
from gateway.call_control import CallControlState, ControlState
from gateway.call_observer import CallObserver, CallObserverError
from gateway.calls import Call
from gateway.observation_state import ObservationDisposition
from gateway.spoken_evidence import (
    CLOSE_QUESTION,
    HANDOFF_QUESTION,
    NORMAL_GOODBYE,
    OFF_TOPIC_GOODBYE,
    SAFETY_QUESTION,
    TEXT_UPDATES_QUESTION,
    TRANSFER_ANNOUNCEMENT,
    issue_review_prompt,
)
from gateway.workflow import WorkflowPhase
from gateway.workflow_actions import WorkflowActions
from gateway.workflow_runtime import WorkflowRuntime
from tests.test_gateway_call_observer import observation

STATUS_LINE = "Report this work order now"


class GroundedCheckpointInterpreter:
    def __init__(self, responses):
        self.responses = responses
        self.sources = []
        self.validator = CallObserver(None, agent_name="fixture", agent_version="1")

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


def address_facts(**values):
    return {
        field: [{"state": "provided", "value": value, "evidence": value, "match": "matched"}]
        for field, value in values.items()
    }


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

    async def stop(self, runtime, task):
        task.cancel()
        result = await asyncio.gather(task, return_exceptions=True)
        self.assertIsInstance(result[0], asyncio.CancelledError)
        await runtime.close()

    def native_runtime(self, responses, *, provider=None):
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
            "on_requested_transfer": AsyncMock(),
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
            self.call, client, self.send, call_context=customer, **kwargs,
        )
        if actions is not None:
            actions.runtime = runtime
        return runtime, client, backend

    def plain_runtime(self, context):
        return WorkflowRuntime(
            self.call, GroundedCheckpointInterpreter({}), self.send,
            on_hazard=self.on_hazard, on_off_topic_close=self.on_off_topic,
            on_normal_close=AsyncMock(), on_requested_transfer=AsyncMock(),
            call_context=context,
        )

    async def opened_context(self, backend):
        self.call.greeting_outcome = "matched"
        self.call.trusted_caller_phone = "+12045550100"
        backend.open.return_value = CallContext(
            str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 1
        )
        context = CallContextSession(self.call, backend)
        await context.open()
        return context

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

    def drained_content(self):
        content = []
        while not self.events.empty():
            content.append(self.events.get_nowait().get("content", ""))
        return " ".join(content)

    async def test_native_delegation_matches_all_components_once_and_reuses_address(self):
        text = "Status please. one hundred Oak St"
        runtime, client, backend = self.native_runtime({
            text: observation(
                intent="status", issue_description=None,
                **address_facts(street_number="one hundred", street_name="Oak St"),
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
                        **address_facts(street_number="100"), street_name=street,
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
                    self.assertNotIn("Chicago", self.drained_content())
                finally:
                    await self.stop(runtime, task)

    async def test_native_other_two_component_pairs_verify_without_inferring_the_third(self):
        values = {"street_number": "100", "street_name": "Oak Street", "city": "Chicago"}
        for fields in (("street_number", "city"), ("street_name", "city")):
            with self.subTest(fields=fields):
                self.setUp()
                text = "Status at " + " ".join(values[field] for field in fields)
                runtime, client, backend = self.native_runtime({
                    text: observation(
                        intent="status", issue_description=None,
                        **address_facts(**{field: values[field] for field in fields}),
                    ),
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

    async def test_failed_address_verification_offers_handoff_without_loading_orders(self):
        text = "Status at 100 Oak Street"
        runtime, _, backend = self.native_runtime({
            text: observation(
                intent="status", issue_description=None,
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
        })
        backend.verify_address.return_value = (
            False, replace(backend.open.return_value, revision=2),
        )
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.next_native_event(
                lambda event: HANDOFF_QUESTION in event.get("content", ""),
            )
            self.assertEqual(runtime.workflow.snapshot.phase, WorkflowPhase.HANDOFF)
            backend.open_orders.assert_not_awaited()
            runtime._on_requested_transfer.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_native_checkpoint_includes_fragments_arriving_during_context_fetch(self):
        text = "Status at 100 Oak Street Chicago"
        runtime, client, backend = self.native_runtime({
            text: observation(
                intent="status", issue_description=None,
                **address_facts(street_number="100", street_name="Oak Street", city="Chicago"),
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
                **address_facts(street_number="100", street_name="Oak Street"),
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
            self.assertNotIn(STATUS_LINE, self.drained_content())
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
            with self.assertLogs("gateway", level="DEBUG") as logs:
                self.native_fragment(runtime, "joke capital", 0)
                await self.native_delegate(runtime)
                await self.next_native_event(
                    lambda event: "Politely redirect" in event.get("content", ""),
                )
            self.assertNotIn("joke capital", "\n".join(logs.output))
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
                **address_facts(street_number="100", street_name="Oak Street"),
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
                **address_facts(street_number="100", street_name="Oak Street"),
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
                        **address_facts(street_number="100", street_name="Oak Street"),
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
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
        })
        interpret = client.interpret

        async def fail_once(source):
            if source.utterance == text:
                raise CallObserverError("synthetic transient failure")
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
                raise CallObserverError("synthetic late failure")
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

    def intake_backend(self, backend, orders):
        def advance(context):
            return replace(context, revision=context.revision + 1)

        backend.open_orders.return_value = orders
        backend.set_issue.side_effect = lambda context, *_: (advance(context), 1)
        backend.safety_event.side_effect = lambda context, *_, **__: advance(context)
        backend.duplicate_snapshot.side_effect = lambda context, *_: (
            advance(context), DuplicateSnapshot(str(uuid4()), orders),
        )
        for method in (backend.duplicate_result, backend.review, backend.text_choice):
            method.side_effect = lambda context, *_: advance(context)

    async def ask(self, runtime, prompt, start):
        event = await self.next_native_event(lambda event: prompt in event.get("content", ""))
        runtime.feed_output({
            "type": "session.thinking.appended", "client_event_id": event["event_id"],
            "end_ms": start - 100,
        })
        self.native_fragment(runtime, prompt, start, caller=False)
        runtime.observer.state.native_delegation_received()
        await asyncio.sleep(0.01)

    async def test_native_intake_creates_only_after_every_gate(self):
        text = "New issue at 100 Oak Street: broken motor"
        runtime, client, backend = self.native_runtime({
            text: observation(
                issue_description="Broken motor",
                **address_facts(street_number="100", street_name="Oak Street"),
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
        })
        self.intake_backend(backend, ())
        order_id = "DEMO-" + backend.open.return_value.context_id + "-1"
        backend.create_order.return_value = CreatedOrder(order_id, "OPEN")
        backend.close.return_value = order_id
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(runtime, SAFETY_QUESTION, 1000)
            backend.create_order.assert_not_awaited()
            self.native_fragment(runtime, "Nobody is in danger", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            await self.ask(runtime, issue_review_prompt("Broken motor"), 2000)
            backend.create_order.assert_not_awaited()
            self.native_fragment(runtime, "That's correct", 2200)
            await self.native_delegate(runtime, "native-3", offset=2300)
            await self.ask(runtime, TEXT_UPDATES_QUESTION, 3000)
            backend.create_order.assert_not_awaited()
            self.native_fragment(runtime, "Yes please", 3200)
            await self.native_delegate(runtime, "native-4", offset=3300)
            await self.next_native_event(
                lambda event: "work order was created" in event.get("content", "")
            )
            self.assertEqual(len(client.sources), 4)
            backend.verify_address.assert_awaited_once()
            backend.safety_event.assert_awaited()
            backend.review.assert_awaited_once()
            backend.text_choice.assert_awaited_once()
            backend.create_order.assert_awaited_once()
        finally:
            await self.stop(runtime, task)

    async def test_native_duplicate_reports_the_matching_order_without_creating(self):
        text = "New issue at 100 Oak Street: broken motor"
        runtime, _, backend = self.native_runtime({
            text: observation(
                issue_description="Broken motor",
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
            "Nobody is in danger": observation(
                intent=None, issue_description=None, safety="no_danger",
                safety_evidence="Nobody is in danger", duplicate_order_ids=["OP-1"],
            ),
        })
        self.intake_backend(backend, (OpenOrder("OP-1", "Broken motor", "OPEN"),))
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(runtime, SAFETY_QUESTION, 1000)
            self.native_fragment(runtime, "Nobody is in danger", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            event = await self.next_native_event(
                lambda event: "already covers the reported issue" in event.get("content", "")
            )
            self.assertIn("Broken motor", event["content"])
            backend.create_order.assert_not_awaited()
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

    async def test_close_retries_transient_backend_failure_during_teardown(self):
        backend = AsyncMock(spec=CallContextBackend)
        backend.close.side_effect = [TimeoutError("temporary"), None]
        runtime = self.plain_runtime(await self.opened_context(backend))
        with self.assertLogs("gateway.workflow_runtime", level="WARNING"):
            await runtime.close()
        self.assertEqual(backend.close.await_count, 2)

    async def test_close_reports_exhausted_backend_failure(self):
        backend = AsyncMock(spec=CallContextBackend)
        backend.close.side_effect = TimeoutError("unavailable")
        runtime = self.plain_runtime(await self.opened_context(backend))
        with self.assertLogs("gateway.workflow_runtime", level="ERROR") as captured:
            with self.assertRaises(TimeoutError):
                await runtime.close()
        self.assertIn("remains unconfirmed", captured.output[0])
        self.assertEqual(backend.close.await_count, 2)

    async def test_runtime_rejects_another_calls_context(self):
        other = Call(
            "other", "event-2", b"other", 0, connection_id="other-connection",
            greeting_outcome="matched", trusted_caller_phone="+12045550100",
        )
        context = CallContextSession(other, AsyncMock(spec=CallContextBackend))
        with self.assertRaises(ValueError):
            self.plain_runtime(context)
        await context.close()

    async def test_runtime_closes_its_bound_backend_context(self):
        backend = AsyncMock(spec=CallContextBackend)
        context = await self.opened_context(backend)
        runtime = self.plain_runtime(context)
        task = asyncio.create_task(runtime.run())
        await asyncio.sleep(0.01)
        await self.stop(runtime, task)
        backend.close.assert_awaited_once_with(
            backend.open.return_value.context_id, "connection"
        )
        self.assertFalse(context.belongs_to(self.call))
